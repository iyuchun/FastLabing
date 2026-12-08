'use strict';
const path = require('path');
const fs = require('fs');
const { spawn } = require('child_process');
const { path7za } = require('7zip-bin');

const { STORAGE, FRAMES_DIR, PROJECTS_DIR, EXPORT_DIR, ZIP_DIR } = require('./storage');

const ZIP_PASSWORD = 'Praaloox@0#';

function sanitizeName(s) {
  return String(s || 'video').replace(/[\\/:*?"<>|\s]+/g, '_');
}

function polygonArea(points) {
  if (!points || points.length < 3) return 0;
  let s = 0;
  for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
    s += points[j][0] * points[i][1] - points[i][0] * points[j][1];
  }
  return Math.abs(s) / 2;
}

function normalizeMask(raw) {
  if (!Array.isArray(raw)) return [];
  const pts = [];
  for (const p of raw) {
    let x, y;
    if (Array.isArray(p)) { x = Number(p[0]); y = Number(p[1]); }
    else { x = Number(p && p.x); y = Number(p && p.y); }
    if (Number.isFinite(x) && Number.isFinite(y)) pts.push([Math.round(x), Math.round(y)]);
  }
  return pts;
}

function zipWith7za(sourceDir, zipPath) {
  return new Promise((resolve, reject) => {
    const args = ['a', '-tzip', `-p${ZIP_PASSWORD}`, '-mem=ZipCrypto', '-y', zipPath, '.'];
    const proc = spawn(path7za, args, { cwd: sourceDir });
    let out = '';
    proc.stdout.on('data', (d) => { out += d.toString(); });
    proc.stderr.on('data', (d) => { out += d.toString(); });
    proc.on('error', (err) => reject(new Error('无法启动 7za：' + err.message)));
    proc.on('close', (code) => {
      if (code === 0) return resolve();
      reject(new Error('7za 加密打包失败：' + out.slice(-500)));
    });
  });
}

/**
 * 导出 COCO 数据集 + box_count.txt + 帧图片，并打包为 ZipCrypto 加密 zip。
 * 返回 { downloadUrl, filename, totalBoxes, categoryName }
 */
async function exportDataset(projectId, categoryName) {
  const framesDir = path.join(FRAMES_DIR, projectId);
  const metaPath = path.join(framesDir, 'meta.json');
  if (!fs.existsSync(metaPath)) throw new Error('未找到分帧结果，请先分帧');
  const meta = JSON.parse(fs.readFileSync(metaPath, 'utf8'));

  const projPath = path.join(PROJECTS_DIR, projectId + '.json');
  const proj = fs.existsSync(projPath) ? JSON.parse(fs.readFileSync(projPath, 'utf8')) : {};
  const annotations = proj.annotations || {};
  const catName = (categoryName && String(categoryName).trim()) || proj.categoryName || 'object';

  // 只导出实际用到的类别：已批量改掉的旧类别（如 object）不再进入 COCO / TXT
  const classNames = [];
  const seenCls = new Set();
  const addCls = (name) => {
    const n = String(name == null ? '' : name).trim();
    if (!n || seenCls.has(n)) return;
    seenCls.add(n);
    classNames.push(n);
  };
  let fallbackUsed = false;
  for (const k in annotations) {
    for (const b of (annotations[k] || [])) {
      if (!b) continue;
      const n = String(b.cls == null ? '' : b.cls).trim();
      if (n) addCls(n);
      else fallbackUsed = true;
    }
  }
  // 没有任何标注，或存在未填类别的框时，才把默认类别补进来
  if (!classNames.length || fallbackUsed) addCls(catName);
  const categories = classNames.map((name, i) => ({ id: i + 1, name, supercategory: '' }));
  const catIdByName = new Map(categories.map((c) => [c.name, c.id]));
  const clsOf = (b) => {
    const n = String((b && b.cls) || catName).trim() || catName;
    return catIdByName.get(n) || 1;
  };

  const exportRoot = path.join(EXPORT_DIR, projectId);
  fs.rmSync(exportRoot, { recursive: true, force: true });
  const annDir = path.join(exportRoot, 'annotations');
  const imgDir = path.join(exportRoot, 'images');
  fs.mkdirSync(annDir, { recursive: true });
  fs.mkdirSync(imgDir, { recursive: true });

  // 复制帧图
  for (const f of meta.files) {
    const src = path.join(framesDir, f);
    if (fs.existsSync(src)) fs.copyFileSync(src, path.join(imgDir, f));
  }

  // 构建 COCO
  const coco = {
    info: {
      description: '视频打框标注工具导出',
      version: '1.0',
      date_created: new Date().toISOString()
    },
    licenses: [],
    images: [],
    annotations: [],
    categories
  };

  let annId = 1;
  let total = 0;
  let totalMasks = 0;
  const perFrame = [];
  const perFrameMasks = [];
  // 按类别统计：框数、掩码数、出现帧数
  const classStats = new Map();
  for (const name of classNames) classStats.set(name, { boxes: 0, masks: 0, frames: new Set() });
  meta.files.forEach((f, idx) => {
    const imageId = idx + 1;
    coco.images.push({ id: imageId, file_name: f, width: meta.width, height: meta.height });
    const boxes = annotations[String(imageId)] || annotations[String(idx + 1)] || [];
    perFrame.push(boxes.length);
    total += boxes.length;
    let maskN = 0;
    for (const b of boxes) {
      const x = Number(b.x) || 0, y = Number(b.y) || 0, w = Number(b.w) || 0, h = Number(b.h) || 0;
      const clsName = String((b && b.cls) || catName).trim() || catName;
      const stats = classStats.get(clsName) || { boxes: 0, masks: 0, frames: new Set() };
      stats.boxes++;
      stats.frames.add(imageId);
      const ann = {
        id: annId++,
        image_id: imageId,
        category_id: clsOf(b),
        bbox: [x, y, w, h],
        area: Math.round(w * h),
        iscrowd: 0,
        track_id: Number(b.id) || 0
      };
      // 分割掩码：COCO polygon 格式 [[x1,y1,x2,y2,...]]
      const pts = normalizeMask(b.mask);
      if (pts.length >= 3) {
        const flat = [];
        for (const p of pts) flat.push(p[0], p[1]);
        ann.segmentation = [flat];
        ann.area = Math.round(polygonArea(pts));
        ann.iscrowd = 0;
        totalMasks++;
        maskN++;
        stats.masks++;
      }
      coco.annotations.push(ann);
    }
    perFrameMasks.push(maskN);
  });
  fs.writeFileSync(path.join(annDir, 'instances_default.json'), JSON.stringify(coco, null, 2));

  // box_count.txt：类别清单 + 各类别标签数量 + 每帧框数 / 掩码数
  const lines = [
    `视频项目: ${projectId}`,
    `目标FPS: ${meta.fps}`,
    `总帧数: ${meta.count}`,
    `类别数: ${categories.length}`,
    '',
    '类别分类:'
  ];
  for (const c of categories) lines.push(`  ${c.id}. ${c.name}`);
  lines.push('', '各类别标签数量:');
  for (const c of categories) {
    const st = classStats.get(c.name) || { boxes: 0, masks: 0, frames: new Set() };
    lines.push(`  ${c.name}: 框 ${st.boxes} 个, 掩码 ${st.masks} 个, 出现 ${st.frames.size} 帧`);
  }
  lines.push(
    `  合计: 框 ${total} 个, 掩码 ${totalMasks} 个`,
    '',
    '每帧框数:'
  );
  meta.files.forEach((f, idx) => lines.push(`${f}: ${perFrame[idx]}`));
  lines.push('', '每帧分割掩码数:');
  meta.files.forEach((f, idx) => lines.push(`${f}: ${perFrameMasks[idx]}`));
  fs.writeFileSync(path.join(exportRoot, 'box_count.txt'), lines.join('\r\n'), 'utf8');

  // 加密打包
  fs.mkdirSync(ZIP_DIR, { recursive: true });
  const zipName = `数据集_${sanitizeName(projectId)}_${Date.now()}.zip`;
  const zipPath = path.join(ZIP_DIR, zipName);
  await zipWith7za(exportRoot, zipPath);

  return {
    downloadUrl: '/api/download/' + zipName,
    filename: zipName,
    totalBoxes: total,
    totalMasks,
    categories: classNames,
    categoryName: catName
  };
}

module.exports = { exportDataset, ZIP_PASSWORD };
