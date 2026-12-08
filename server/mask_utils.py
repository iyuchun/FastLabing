# -*- coding: utf-8 -*-
"""分割掩码与多边形互转工具（SAM2 / SAM3 worker 共用）。

约定：
- 掩码是二值 / logits 的 HxW（或 1xHxW）数组，>0 视为前景。
- 多边形是 [[x, y], ...] 的整数像素坐标，至少 10 个点、最多 120 个点，
  便于前端直接绘制和 COCO segmentation 导出。
"""
import numpy as np

try:
    import cv2
except Exception:  # pragma: no cover - 环境缺少 opencv 时退化为空掩码
    cv2 = None

MIN_POINTS = 10
MAX_POINTS = 120


def _binary(mask, width, height):
    arr = mask.detach().cpu().numpy() if hasattr(mask, "detach") else np.asarray(mask)
    while arr.ndim > 2:
        arr = arr[0]
    if arr.ndim != 2:
        return None
    binary = (arr > 0).astype(np.uint8)
    if width > 0 and height > 0 and (binary.shape[1] != width or binary.shape[0] != height):
        if cv2 is None:
            return None
        binary = cv2.resize(binary, (width, height), interpolation=cv2.INTER_NEAREST)
    return binary


def _dedupe(points):
    out = []
    for x, y in points:
        p = [int(x), int(y)]
        if not out or out[-1] != p:
            out.append(p)
    if len(out) > 1 and out[0] == out[-1]:
        out.pop()
    return out


def _resample(points, n):
    if len(points) <= n:
        return points
    idx = np.linspace(0, len(points) - 1, n).round().astype(int)
    return [points[i] for i in idx]


def mask_to_polygon(mask, width, height, min_points=MIN_POINTS, max_points=MAX_POINTS):
    """把掩码转成外轮廓多边形；失败返回 None。"""
    if cv2 is None:
        return None
    binary = _binary(mask, width, height)
    if binary is None or binary.sum() < 4:
        return None

    contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    if not contours:
        return None
    contour = max(contours, key=cv2.contourArea)
    if cv2.contourArea(contour) < 4:
        return None

    eps = max(0.8, 0.0015 * cv2.arcLength(contour, True))
    approx = cv2.approxPolyDP(contour, eps, True).reshape(-1, 2)
    pts = [[int(p[0]), int(p[1])] for p in approx]

    # 规范要求掩码不少于 10 个点：轮廓太简单时从原始边界均匀取点
    if len(pts) < min_points:
        raw = [[int(p[0][0]), int(p[0][1])] for p in contour]
        raw = _dedupe(raw)
        if len(raw) < min_points:
            return None
        pts = _resample(raw, min_points)

    if len(pts) > max_points:
        pts = _resample(pts, max_points)

    pts = _dedupe(pts)
    if len(pts) < 3:
        return None
    if width > 0:
        for p in pts:
            p[0] = max(0, min(width - 1, p[0]))
    if height > 0:
        for p in pts:
            p[1] = max(0, min(height - 1, p[1]))
    return pts


def polygon_to_mask(points, width, height):
    """把前端多边形（像素坐标）栅格化成二值掩码；失败返回 None。"""
    if cv2 is None or width <= 0 or height <= 0:
        return None
    pts = []
    for p in points or []:
        try:
            if isinstance(p, dict):
                x, y = float(p.get("x")), float(p.get("y"))
            else:
                x, y = float(p[0]), float(p[1])
        except (TypeError, ValueError, IndexError):
            continue
        if not np.isfinite(x) or not np.isfinite(y):
            continue
        pts.append([max(0.0, min(width - 1.0, x)), max(0.0, min(height - 1.0, y))])
    if len(pts) < 3:
        return None
    mask = np.zeros((height, width), dtype=np.uint8)
    cv2.fillPoly(mask, [np.round(np.asarray(pts, dtype=np.float32)).astype(np.int32)], 1)
    if mask.sum() < 4:
        return None
    return mask.astype(bool)


def dilate_mask(mask, px=2):
    """轻微膨胀掩码，确保遮挡边界能切断目标掩码的细连接。"""
    if cv2 is None or mask is None or px <= 0:
        return mask
    k = np.ones((px * 2 + 1, px * 2 + 1), dtype=np.uint8)
    return cv2.dilate(mask.astype(np.uint8), k, iterations=1).astype(bool)


def subtract_polygons(target, excludes, width, height):
    """从 target 多边形中扣除 excludes 多边形，返回最大外轮廓；失败返回 None。"""
    mask = polygon_to_mask(target, width, height)
    if mask is None:
        return None
    for poly in excludes or []:
        em = polygon_to_mask(poly, width, height)
        if em is not None:
            mask &= ~dilate_mask(em, 2)
    if int(mask.sum()) < 16:
        return None
    return mask_to_polygon(mask, width, height)


def polygon_area(points):
    if not points or len(points) < 3:
        return 0.0
    s = 0.0
    j = len(points) - 1
    for i in range(len(points)):
        s += points[j][0] * points[i][1] - points[i][0] * points[j][1]
        j = i
    return abs(s) / 2.0
