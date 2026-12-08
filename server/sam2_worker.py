# -*- coding: utf-8 -*-
"""SAM2.1 跟踪工作进程（框提示视频跟踪）。

协议与 sam3_worker.py 一致，按行收发 JSON：
  输入: {"type":"track","reqId":1,"framesDir":"...","startFrame":1,"count":30,
         "totalFrames":1010,"box":{"x":0,"y":0,"w":100,"h":100},"id":1,"fillMissing":true,
         "seedMask":[[x,y],...],"negBoxes":[{"x":0,"y":0,"w":10,"h":10},...]}
  输出: {"type":"ready"} / {"type":"status","message":"..."}
         {"type":"progress","reqId":1,"done":5,"total":30}
         {"type":"result","reqId":1,"boxes":[{"frame":1,"x":0,"y":0,"w":100,"h":100}, ...]}
         {"type":"error","reqId":1,"message":"..."}
"""
import contextlib
import gc
import json
import os
import shutil
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
CKPT = os.path.abspath(
    os.environ.get("SAM2_CKPT") or os.path.join(_BASE, "models", "sam2.1_hiera_tiny.pt")
)
CONFIG = os.environ.get("SAM2_CONFIG", "configs/sam2.1/sam2.1_hiera_t.yaml")
TMP_ROOT = os.environ.get("SAM2_TMP_DIR", "")
MAX_FRAMES = 300

# 复制真实 stdout 用于协议输出，再把 fd 1 重定向到 stderr，
# 避免模型/第三方库的 print、进度条污染 NDJSON 协议。
_out = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
sys.stdout = sys.stderr

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

from mask_utils import mask_to_polygon, polygon_to_mask, dilate_mask  # noqa: E402

_predictor = None
_image_predictor = None


def send(obj):
    _out.write(json.dumps(obj, ensure_ascii=False) + "\n")
    _out.flush()


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def get_predictor():
    global _predictor
    if _predictor is None:
        if not os.path.exists(CKPT):
            raise RuntimeError("找不到 SAM2 权重：" + CKPT)
        send({"type": "status", "message": "正在加载 SAM2.1 模型…"})
        from sam2.build_sam import build_sam2_video_predictor

        with contextlib.redirect_stdout(sys.stderr):
            _predictor = build_sam2_video_predictor(
                CONFIG, CKPT, device="cuda", apply_postprocessing=False
            )
        send({"type": "status", "message": "SAM2.1 模型加载完成"})
    return _predictor


def get_image_predictor():
    """负样本模式用的图像分割器：逐帧用「上一帧掩码 + 负点」精修目标掩码。"""
    global _image_predictor
    if _image_predictor is None:
        if not os.path.exists(CKPT):
            raise RuntimeError("找不到 SAM2 权重：" + CKPT)
        send({"type": "status", "message": "正在加载 SAM2.1 图像分割模型…"})
        from sam2.build_sam import build_sam2
        from sam2.sam2_image_predictor import SAM2ImagePredictor

        with contextlib.redirect_stdout(sys.stderr):
            _image_predictor = SAM2ImagePredictor(build_sam2(CONFIG, CKPT, device="cuda"))
        send({"type": "status", "message": "SAM2.1 图像分割模型加载完成"})
    return _image_predictor


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def clipped_mask(mask, img_w, img_h, rect=None):
    """把掩码裁剪到画面内；可选再裁剪到指定矩形，避免点提示结果跑出目标框。"""
    arr = mask.detach().cpu().numpy() if hasattr(mask, "detach") else np.asarray(mask)
    while arr.ndim > 2:
        arr = arr[0]
    arr = arr > 0
    out = np.zeros((img_h, img_w), dtype=bool)
    if rect is None:
        xa, ya, xb, yb = 0, 0, img_w, img_h
    else:
        xa, ya, xb, yb = rect
    xa = int(clamp(xa, 0, img_w))
    xb = int(clamp(xb, 0, img_w))
    ya = int(clamp(ya, 0, img_h))
    yb = int(clamp(yb, 0, img_h))
    if xb > xa and yb > ya:
        out[ya:yb, xa:xb] = arr[ya:yb, xa:xb]
    return out


def to_mask_input(mask):
    """把上一帧的二值掩码转成图像分割器可用的低分辨率 logits 提示。"""
    import cv2

    small = cv2.resize(mask.astype(np.float32), (256, 256), interpolation=cv2.INTER_NEAREST)
    return ((small * 2 - 1) * 10)[None]


def mask_to_box(mask, img_w, img_h):
    arr = mask.detach().cpu().numpy() if hasattr(mask, "detach") else np.asarray(mask)
    while arr.ndim > 2:
        arr = arr[0]
    ys, xs = np.nonzero(arr > 0.0)
    if not len(xs):
        return None
    x1, x2 = int(xs.min()), int(xs.max())
    y1, y2 = int(ys.min()), int(ys.max())
    x = clamp(x1, 0, img_w - 1)
    y = clamp(y1, 0, img_h - 1)
    w = clamp(x2 - x1, 1, img_w - x)
    h = clamp(y2 - y1, 1, img_h - y)
    if w < 2 or h < 2:
        return None
    return {"x": int(x), "y": int(y), "w": int(w), "h": int(h)}


def prepare_frames(frames_dir, start, count, tmp_dir):
    """用硬链接（失败则复制）把需要的帧放进临时目录，文件名按序排列。"""
    os.makedirs(tmp_dir, exist_ok=True)
    total = 0
    for i in range(count):
        src = os.path.join(frames_dir, "frame_%06d.jpg" % (start + i))
        if not os.path.exists(src):
            raise RuntimeError("缺少帧文件：" + os.path.basename(src))
        dst = os.path.join(tmp_dir, "%05d.jpg" % (i + 1))
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)
        total += 1
    return total


def sample_negative_points(neg_boxes, img_w, img_h, positive_box):
    """从其他 ID 的框内采样负点；优先取目标框外的区域，避免误伤目标本身。"""
    x1, y1, x2, y2 = positive_box
    points = []
    for nb in neg_boxes[:6]:
        bx = clamp(float(nb.get("x", 0)), 0, img_w - 2)
        by = clamp(float(nb.get("y", 0)), 0, img_h - 2)
        bw = clamp(float(nb.get("w", 0)), 1, img_w - bx)
        bh = clamp(float(nb.get("h", 0)), 1, img_h - by)
        if bw < 2 or bh < 2:
            continue
        candidates = [
            (bx + bw * 0.25, by + bh * 0.25),
            (bx + bw * 0.75, by + bh * 0.25),
            (bx + bw * 0.25, by + bh * 0.75),
            (bx + bw * 0.75, by + bh * 0.75),
            (bx + bw * 0.5, by + bh * 0.5),
        ]
        outside = [p for p in candidates if not (x1 <= p[0] <= x2 and y1 <= p[1] <= y2)]
        points.extend(outside[:3] if outside else [candidates[-1]])
    return points[:12]


def sample_positive_points(seed_mask, box, neg_points, img_w, img_h, limit=16):
    """负样本模式的首帧正点：优先取框上部中央（头 / 肩），
    避免取到下方遮挡者的区域，把整块并回来。"""
    x1, y1, x2, y2 = box
    points = []
    for ry in (0.10, 0.20, 0.30, 0.40, 0.50):
        for rx in (0.15, 0.275, 0.40, 0.525, 0.65):
            px = x1 + (x2 - x1) * rx
            py = y1 + (y2 - y1) * ry
            ix = int(clamp(px, 0, img_w - 1))
            iy = int(clamp(py, 0, img_h - 1))
            if seed_mask is not None and not bool(seed_mask[iy, ix]):
                continue
            if neg_points and min((px - nx) ** 2 + (py - ny) ** 2 for nx, ny in neg_points) < 40 * 40:
                continue
            points.append((px, py))
    if not points:
        cx, cy = (x1 + x2) * 0.5, (y1 + y2) * 0.5
        points = [(cx, cy), (cx, y1 + (y2 - y1) * 0.2),
                  (x1 + (x2 - x1) * 0.3, y1 + (y2 - y1) * 0.3)]
    return points[:limit]


def handle_neg_track(req_id, frames_dir, start, count, box, return_masks,
                     seed_mask, exclude_masks, user_neg_points):
    """负样本模式：逐帧精修掩码。

    视频传播会把前面的遮挡者重新并回来（负点只在起点帧有效），
    所以改为逐帧图像分割：
      首帧 = 种子掩码上部的正点 + 用户负点，得到只含目标的紧掩码；
      后续帧 = 上一帧掩码 + 固定负点重新分割，持续排除遮挡者。
    """
    from PIL import Image as PILImage

    send({"type": "status", "message": "负样本模式：逐帧精修掩码，速度较慢但会持续排除遮挡者…"})
    with PILImage.open(os.path.join(frames_dir, "frame_%06d.jpg" % start)) as im0:
        img_w, img_h = im0.size

    x1 = clamp(float(box["x"]), 0, img_w - 2)
    y1 = clamp(float(box["y"]), 0, img_h - 2)
    x2 = clamp(float(box["x"]) + float(box["w"]), x1 + 1, img_w)
    y2 = clamp(float(box["y"]) + float(box["h"]), y1 + 1, img_h)

    seed_arr = polygon_to_mask(seed_mask, img_w, img_h) if seed_mask else None
    if seed_arr is not None and exclude_masks:
        cleaned = seed_arr.copy()
        for poly in exclude_masks:
            ex = polygon_to_mask(poly, img_w, img_h)
            if ex is not None:
                cleaned &= ~dilate_mask(ex, 2)
        if int(cleaned.sum()) >= max(16, int(seed_arr.sum() * 0.25)):
            seed_arr = cleaned
            send({"type": "status", "message": "已用其他 ID 的掩码剔除种子中的重叠区域…"})

    neg_pts = [(clamp(float(p.get("x", 0)), 0, img_w - 1),
                clamp(float(p.get("y", 0)), 0, img_h - 1)) for p in user_neg_points[:20]]
    pos_pts = sample_positive_points(seed_arr, (x1, y1, x2, y2), neg_pts, img_w, img_h)

    predictor = get_image_predictor()
    boxes = {}
    prev_mask = None
    prev_area = 0
    for i in range(count):
        frame_no = start + i
        path = os.path.join(frames_dir, "frame_%06d.jpg" % frame_no)
        if not os.path.exists(path):
            raise RuntimeError("缺少帧文件：" + os.path.basename(path))
        with PILImage.open(path) as im:
            image = np.array(im.convert("RGB"))
        predictor.set_image(image)

        if prev_mask is None:
            coords = np.asarray(pos_pts + neg_pts, dtype=np.float32)
            labels = np.array([1] * len(pos_pts) + [0] * len(neg_pts), dtype=np.int32)
            masks, scores, _ = predictor.predict(
                point_coords=coords, point_labels=labels, multimask_output=True)
        else:
            masks, scores, _ = predictor.predict(
                point_coords=np.asarray(neg_pts, dtype=np.float32),
                point_labels=np.zeros(len(neg_pts), dtype=np.int32),
                mask_input=to_mask_input(prev_mask), multimask_output=True)

        best = None
        for m, s in zip(masks, scores):
            arr = np.asarray(m) > 0
            area = int(arr.sum())
            if area < 16:
                continue
            if prev_mask is None:
                # 首帧优先不含负点的候选，再取分数最高
                neg_hit = sum(
                    1 for nx, ny in neg_pts
                    if 0 <= int(ny) < img_h and 0 <= int(nx) < img_w and bool(arr[int(ny), int(nx)])
                )
                key = (neg_hit, -float(s))
            else:
                # 后续帧限制面积突变，避免跳到别的物体
                if area < prev_area * 0.25 or area > prev_area * 2.5:
                    continue
                key = (-float(s),)
            if best is None or key < best[0]:
                best = (key, arr, area)
        if best is None:
            raise RuntimeError("第 %d 帧未分割到目标，请调整负样本点或缩短跟踪范围" % frame_no)

        prev_mask = best[1]
        prev_area = best[2]
        frame_mask = clipped_mask(prev_mask, img_w, img_h)
        bb = mask_to_box(frame_mask, img_w, img_h)
        if bb is None:
            raise RuntimeError("第 %d 帧掩码为空，请调整负样本点" % frame_no)
        if return_masks:
            poly = mask_to_polygon(frame_mask, img_w, img_h)
            if poly:
                bb["mask"] = poly
        boxes[frame_no] = bb
        send({"type": "progress", "reqId": req_id, "done": i + 1, "total": count})

    result = [{"frame": f, **b} for f, b in sorted(boxes.items())]
    send({"type": "result", "reqId": req_id, "startFrame": start,
          "total": count, "boxes": result})


def handle_track(req):
    import torch

    req_id = req.get("reqId")
    frames_dir = req["framesDir"]
    start = int(req["startFrame"])
    count = int(req["count"])
    total_frames = int(req.get("totalFrames") or 0)
    box = req["box"]
    return_masks = bool(req.get("returnMasks"))
    seed_mask = req.get("seedMask")
    neg_boxes = req.get("negBoxes") or []
    exclude_masks = req.get("excludeMasks") or []
    user_neg_points = req.get("negPoints") or []

    if total_frames > 0:
        count = min(count, total_frames - start + 1)
    count = int(clamp(count, 1, MAX_FRAMES))

    # 负样本点走逐帧精修，才能持续排除移动中的遮挡者
    if user_neg_points:
        handle_neg_track(req_id, frames_dir, start, count, box, return_masks,
                         seed_mask, exclude_masks, user_neg_points)
        return

    tmp_root = TMP_ROOT or os.path.join(frames_dir, "..", "..", "tmp")
    tmp_dir = os.path.abspath(os.path.join(tmp_root, "sam2_%d_%s" % (os.getpid(), req_id)))
    state = None
    try:
        send({"type": "status", "message": "正在准备帧序列…"})
        prepare_frames(frames_dir, start, count, tmp_dir)
        with Image.open(os.path.join(frames_dir, "frame_%06d.jpg" % start)) as im0:
            img_w, img_h = im0.size

        predictor = get_predictor()
        send({"type": "status", "message": "正在初始化视频会话…"})
        state = predictor.init_state(video_path=tmp_dir, offload_video_to_cpu=True)

        x1 = clamp(float(box["x"]), 0, img_w - 2)
        y1 = clamp(float(box["y"]), 0, img_h - 2)
        x2 = clamp(float(box["x"]) + float(box["w"]), x1 + 1, img_w)
        y2 = clamp(float(box["y"]) + float(box["h"]), y1 + 1, img_h)

        seed_arr = polygon_to_mask(seed_mask, img_w, img_h) if seed_mask else None
        if seed_arr is not None and exclude_masks:
            cleaned = seed_arr.copy()
            for poly in exclude_masks:
                ex = polygon_to_mask(poly, img_w, img_h)
                if ex is not None:
                    cleaned &= ~dilate_mask(ex, 2)
            if int(cleaned.sum()) >= max(16, int(seed_arr.sum() * 0.25)):
                seed_arr = cleaned
                send({"type": "status", "message": "已用其他 ID 的掩码剔除种子中的重叠区域…"})
            else:
                send({"type": "status", "message": "重叠过多，保留原种子掩码…"})
        if seed_arr is not None:
            send({"type": "status", "message": "正在用上一帧已有掩码作为跟踪种子…"})
            frame_idx, obj_ids, masks = predictor.add_new_mask(
                state, frame_idx=0, obj_id=1, mask=seed_arr,
            )
        else:
            neg_points = sample_negative_points(neg_boxes, img_w, img_h, (x1, y1, x2, y2))
            if neg_points:
                send({"type": "status", "message": "正在用提示框 + %d 个负样本点推理首帧…" % len(neg_points)})
                frame_idx, obj_ids, masks = predictor.add_new_points_or_box(
                    state, frame_idx=0, obj_id=1,
                    points=np.asarray(neg_points, dtype=np.float32),
                    labels=np.zeros(len(neg_points), dtype=np.int32),
                    box=np.array([x1, y1, x2, y2], dtype=np.float32),
                )
            else:
                send({"type": "status", "message": "正在根据提示框推理首帧…"})
                frame_idx, obj_ids, masks = predictor.add_new_points_or_box(
                    state, frame_idx=0, obj_id=1,
                    box=np.array([x1, y1, x2, y2], dtype=np.float32),
                )
        boxes = {}
        prompt_mask = clipped_mask(masks[0], img_w, img_h)
        bb = mask_to_box(prompt_mask, img_w, img_h)
        if bb is None:
            raise RuntimeError("提示框未命中目标，请调整框的位置或大小")
        if return_masks:
            poly = mask_to_polygon(prompt_mask, img_w, img_h)
            if poly:
                bb["mask"] = poly
        boxes[start] = bb

        done = 1
        send({"type": "progress", "reqId": req_id, "done": done, "total": count})

        for fi, ids, masks in predictor.propagate_in_video(
            state, start_frame_idx=0,
            max_frame_num_to_track=count - 1, reverse=False,
        ):
            fi = int(fi)
            if fi == 0:
                continue
            frame_mask = clipped_mask(masks[0], img_w, img_h)
            bb = mask_to_box(frame_mask, img_w, img_h)
            if bb is not None:
                if return_masks:
                    poly = mask_to_polygon(frame_mask, img_w, img_h)
                    if poly:
                        bb["mask"] = poly
                boxes[start + fi] = bb
            done += 1
            send({"type": "progress", "reqId": req_id, "done": done, "total": count})

        result = [{"frame": f, **b} for f, b in sorted(boxes.items())]
        send({"type": "result", "reqId": req_id, "startFrame": start,
              "total": count, "boxes": result})
    finally:
        if state is not None:
            try:
                predictor.reset_state(state)
            except Exception as e:
                log("reset_state 失败: %s" % e)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        gc.collect()
        try:
            torch.cuda.empty_cache()
        except Exception:
            pass


def main():
    send({"type": "ready"})
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as e:
            send({"type": "error", "reqId": None, "message": "无法解析请求: %s" % e})
            continue
        req_type = req.get("type")
        if req_type == "ping":
            send({"type": "pong"})
            continue
        if req_type != "track":
            send({"type": "error", "reqId": req.get("reqId"), "message": "未知请求类型: %s" % req_type})
            continue
        try:
            handle_track(req)
        except Exception as e:
            log("track 失败: %r" % e)
            send({"type": "error", "reqId": req.get("reqId"), "message": str(e)})


if __name__ == "__main__":
    main()
