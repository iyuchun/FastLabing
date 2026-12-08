# -*- coding: utf-8 -*-
"""SAM2.1 图像分割 worker：把矩形框提示转成分割掩码。

与 sam2_worker.py 使用相同的 NDJSON 协议，但常驻进程、支持多次请求：
  输入: {"type":"box2mask","reqId":1,"framesDir":"...","outPath":"...",
         "items":[{"frame":3,"boxes":[{"id":1,"x":0,"y":0,"w":100,"h":100}]}]}
  输出: {"type":"ready"} / {"type":"status","message":"..."}
        {"type":"progress","reqId":1,"done":3,"total":10,"found":5}
        {"type":"result","reqId":1,"outPath":"...","maskCount":5,"elapsedSec":1.2}
        {"type":"error","reqId":1,"message":"..."}

把框的掩码写进 outPath（而不是 stdout），避免大 JSON 阻塞协议行。
"""
import gc
import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
CKPT = os.path.abspath(
    os.environ.get("SAM2_CKPT") or os.path.join(_BASE, "models", "sam2.1_hiera_tiny.pt")
)
CONFIG = os.environ.get("SAM2_CONFIG", "configs/sam2.1/sam2.1_hiera_t.yaml")

# 复制真实 stdout 用于协议输出，再把 fd 1 重定向到 stderr，避免日志污染协议。
_out = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
sys.stdout = sys.stderr

from PIL import Image  # noqa: E402

_predictor = None


def send(obj):
    _out.write(json.dumps(obj, ensure_ascii=False) + "\n")
    _out.flush()


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def get_predictor():
    global _predictor
    if _predictor is None:
        if not os.path.exists(CKPT):
            raise RuntimeError("找不到 SAM2 权重：" + CKPT)
        send({"type": "status", "message": "正在加载 SAM 2.1 分割模型（首次约 3~5 秒）…"})
        from sam2.build_sam import build_sam2
        from sam2.sam2_image_predictor import SAM2ImagePredictor

        model = build_sam2(CONFIG, CKPT, device="cuda")
        _predictor = SAM2ImagePredictor(model)
        send({"type": "status", "message": "SAM 2.1 分割模型加载完成"})
    return _predictor


def handle(req):
    import numpy as np
    from mask_utils import mask_to_polygon

    req_id = req.get("reqId")
    frames_dir = req.get("framesDir")
    out_path = req.get("outPath")
    items = req.get("items")
    if not frames_dir or not isinstance(items, list) or not items:
        raise RuntimeError("缺少 framesDir / items")
    if not out_path:
        raise RuntimeError("缺少 outPath")

    predictor = get_predictor()
    t0 = time.time()
    results = []
    found = 0
    total = len(items)

    for idx, item in enumerate(items):
        frame = int(item.get("frame") or 0)
        boxes = item.get("boxes") or []
        if frame < 1 or not boxes:
            send({"type": "progress", "reqId": req_id, "done": idx + 1,
                  "total": total, "found": found})
            continue
        path = os.path.join(frames_dir, "frame_%06d.jpg" % frame)
        if not os.path.exists(path):
            raise RuntimeError("缺少帧文件：" + os.path.basename(path))

        with Image.open(path) as im:
            image = im.convert("RGB")
            width, height = image.size
            arr = np.asarray(image)

        predictor.set_image(arr)
        masks_out = []
        for b in boxes:
            try:
                x = clamp(float(b.get("x") or 0), 0, width - 2)
                y = clamp(float(b.get("y") or 0), 0, height - 2)
                w = clamp(float(b.get("w") or 0), 1, width - x)
                h = clamp(float(b.get("h") or 0), 1, height - y)
                if w < 2 or h < 2:
                    continue
                mask, _scores, _logits = predictor.predict(
                    box=np.array([x, y, x + w, y + h], dtype=np.float32),
                    multimask_output=False,
                )
                if mask.ndim == 3:
                    mask = mask[0]
                points = mask_to_polygon(mask, width, height)
                if not points:
                    continue
                masks_out.append({
                    "id": int(b.get("id") or 0),
                    "x": int(round(x)), "y": int(round(y)),
                    "w": int(round(w)), "h": int(round(h)),
                    "mask": points,
                })
                found += 1
            except Exception as e:  # 单个框失败不影响整批
                log("框分割失败 frame=%s id=%s: %r" % (frame, b.get("id"), e))

        if masks_out:
            results.append({"frame": frame, "masks": masks_out})
        send({"type": "progress", "reqId": req_id, "done": idx + 1,
              "total": total, "found": found})

    data = {"items": results, "maskCount": found}
    tmp = out_path + ".part"
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, out_path)

    send({"type": "result", "reqId": req_id, "outPath": out_path,
          "maskCount": found, "elapsedSec": round(time.time() - t0, 1)})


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
        if req_type != "box2mask":
            send({"type": "error", "reqId": req.get("reqId"),
                  "message": "未知请求类型: %s" % req_type})
            continue
        try:
            handle(req)
        except Exception as e:
            log("box2mask 失败: %r" % e)
            send({"type": "error", "reqId": req.get("reqId"), "message": str(e)})
        finally:
            gc.collect()
            try:
                import torch
                torch.cuda.empty_cache()
            except Exception:
                pass


if __name__ == "__main__":
    main()
