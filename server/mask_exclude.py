"""按其他 ID 的掩码剔除重叠区域。

stdin: {"width":W,"height":H,"items":[{"target":[[x,y],...],"excludes":[[[x,y],...],...]}]}
stdout: {"results":[{"mask":[[x,y],...] | null, "error":"..."}]}
"""
import json
import sys

from mask_utils import subtract_polygons


def main():
    try:
        data = json.load(sys.stdin)
    except Exception as exc:
        print(json.dumps({"results": [], "error": "JSON 解析失败: %s" % exc}, ensure_ascii=False))
        return

    width = int(data.get("width") or 0)
    height = int(data.get("height") or 0)
    results = []
    for item in data.get("items") or []:
        try:
            poly = subtract_polygons(
                item.get("target") or [],
                item.get("excludes") or [],
                width,
                height,
            )
            results.append({"mask": poly})
        except Exception as exc:
            results.append({"mask": None, "error": str(exc)})
    print(json.dumps({"results": results}, ensure_ascii=False))


if __name__ == "__main__":
    main()
