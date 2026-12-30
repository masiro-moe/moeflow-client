"""PP-OCRv6 det/rec 后处理 + 块内「行 → 原文」合并（task-216）。

算法部分**照 `C:\\msr\\nekoneko-v8-30p-bench\\run_bench.py` L481–693 的 PP-OCRv6 实现移植**
（DBPostProcess 自 PaddleOCR 适配，Apache-2.0），阈值/公式均未改：
`_get_mini_boxes` / `_box_score_fast` / `_unclip` / `_boxes_from_bitmap` /
`_get_rotate_crop_image` / `_resize_norm_rec` / `_ctc_decode`。

模块可在没有 cv2 / pyclipper / onnxruntime 的环境里导入（重依赖在函数内按需 import）；
`ctc_decode` / `resize_norm_rec` / 行合并只需 numpy。
"""

from __future__ import annotations

import math
from typing import Any, Sequence

#: 识别输入：高 48；基准宽 320（rec 动态加宽：max(320, ceil(48 * w/h))）
REC_IMG_H = 48
REC_BASE_W = 320


# ---------------------------------------------------------------------------
# DB det 后处理（复刻 PaddleOCR / bench）
# ---------------------------------------------------------------------------
def get_mini_boxes(contour: Any) -> tuple[list[Any], float]:
    """`cv2.minAreaRect` → 顺时针四角点（左上起）+ 短边长度（bench `_get_mini_boxes`）。"""
    import cv2  # noqa: PLC0415 - 可选依赖

    rect = cv2.minAreaRect(contour)
    points = sorted(list(cv2.boxPoints(rect)), key=lambda x: x[0])
    i1, i2, i3, i4 = 0, 1, 2, 3
    if points[1][1] > points[0][1]:
        i1, i4 = 0, 1
    else:
        i1, i4 = 1, 0
    if points[3][1] > points[2][1]:
        i2, i3 = 2, 3
    else:
        i2, i3 = 3, 2
    return [points[i1], points[i2], points[i3], points[i4]], float(min(rect[1]))


def box_score_fast(pred: Any, box: Any) -> float:
    """框内 DB 概率均值（bench `_box_score_fast`；`box` 已是 (N,2) 浮点数组）。"""
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415

    h, w = pred.shape[:2]
    box = box.copy()
    xmin = int(np.clip(np.floor(box[:, 0].min()), 0, w - 1))
    xmax = int(np.clip(np.ceil(box[:, 0].max()), 0, w - 1))
    ymin = int(np.clip(np.floor(box[:, 1].min()), 0, h - 1))
    ymax = int(np.clip(np.ceil(box[:, 1].max()), 0, h - 1))
    mask = np.zeros((ymax - ymin + 1, xmax - xmin + 1), dtype=np.uint8)
    box[:, 0] -= xmin
    box[:, 1] -= ymin
    cv2.fillPoly(mask, box.reshape(1, -1, 2).astype("int32"), 1)
    return float(cv2.mean(pred[ymin : ymax + 1, xmin : xmax + 1], mask)[0])


def unclip(box: Any, ratio: float) -> list[Any]:
    """按 DB 公式外扩框（pyclipper）；返回多边形列表（bench `_unclip`）。"""
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    import pyclipper  # noqa: PLC0415

    pts = box.astype(np.float32)
    area = float(cv2.contourArea(pts))
    perimeter = float(cv2.arcLength(pts, True))
    if perimeter <= 0:
        return []
    distance = area * ratio / perimeter
    offset = pyclipper.PyclipperOffset()
    offset.AddPath(
        [tuple(map(float, p)) for p in box], pyclipper.JT_ROUND, pyclipper.ET_CLOSEDPOLYGON
    )
    return offset.Execute(distance)


def boxes_from_bitmap(
    pred: Any,
    bitmap: Any,
    dest_w: int,
    dest_h: int,
    *,
    box_thresh: float = 0.45,
    unclip_ratio: float = 1.4,
    max_candidates: int = 3000,
) -> tuple[Any, list[float]]:
    """DB 概率图 → 文本框（`(N,4,2)` int32，目标图坐标）+ det 分数（bench `_boxes_from_bitmap`）。"""
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415

    height, width = bitmap.shape
    contours, _ = cv2.findContours(
        (bitmap.astype(np.uint8) * 255), cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE
    )
    max_candidates = min(len(contours), int(max_candidates))
    boxes: list[Any] = []
    scores: list[float] = []
    for index in range(max_candidates):
        contour = contours[index]
        pts, sside = get_mini_boxes(contour)
        if sside < 3:
            continue
        pts = np.asarray(pts, dtype=np.float32)
        score = box_score_fast(pred, pts.reshape(-1, 2))
        if score < float(box_thresh):
            continue
        expanded = unclip(pts, float(unclip_ratio))
        if len(expanded) != 1:
            continue
        box_arr = np.asarray(expanded[0], dtype=np.float32).reshape(-1, 1, 2)
        box, sside = get_mini_boxes(box_arr)
        if sside < 5:  # min_size(3) + 2
            continue
        box = np.asarray(box, dtype=np.float32)
        box[:, 0] = np.clip(np.round(box[:, 0] / width * dest_w), 0, dest_w)
        box[:, 1] = np.clip(np.round(box[:, 1] / height * dest_h), 0, dest_h)
        boxes.append(box.astype("int32"))
        scores.append(float(score))
    if not boxes:
        return np.zeros((0, 4, 2), dtype="int32"), []
    return np.asarray(boxes, dtype="int32"), scores


def get_rotate_crop_image(img: Any, points: Any) -> Any:
    """按四点透视裁正成水平行图；高宽比 ≥1.5（竖排）时 rot90（bench `_get_rotate_crop_image`）。"""
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415

    points = np.asarray(points, dtype=np.float32)
    w = int(max(np.linalg.norm(points[0] - points[1]), np.linalg.norm(points[2] - points[3])))
    h = int(max(np.linalg.norm(points[0] - points[3]), np.linalg.norm(points[1] - points[2])))
    w, h = max(2, w), max(2, h)
    dst_pts = np.array([[0, 0], [w, 0], [w, h], [0, h]], dtype=np.float32)
    M = cv2.getPerspectiveTransform(points.astype(np.float32), dst_pts)
    crop = cv2.warpPerspective(
        img, M, (w, h), borderMode=cv2.BORDER_REPLICATE, flags=cv2.INTER_CUBIC
    )
    if crop.shape[0] * 1.0 / crop.shape[1] >= 1.5:
        crop = np.rot90(crop)
    return crop


def resize_norm_rec(img: Any, img_h: int = REC_IMG_H, img_w: int = REC_BASE_W) -> Any:
    """PaddleOCR 风格 BGR rec 预处理：高 48、动态宽、/255 → (x-0.5)/0.5、右侧补 0（bench `_resize_norm_rec`）。

    返回 `(3, img_h, img_w)` float32；未缩放区域（右侧 padding）为 0。
    """
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415

    h, w = img.shape[:2]
    ratio = w / float(h)
    resized_w = min(img_w, int(math.ceil(img_h * ratio)))
    resized_w = max(1, resized_w)
    resized = cv2.resize(img, (resized_w, img_h))
    x = resized.astype(np.float32).transpose(2, 0, 1) / 255.0
    x -= 0.5
    x /= 0.5
    padded = np.zeros((3, img_h, img_w), dtype=np.float32)
    padded[:, :, :resized_w] = x
    return padded


def ctc_decode(probs: Any, characters: Sequence[str]) -> tuple[str, float]:
    """贪心 CTC 解码（ONNX rec 输出已含 Softmax）；返回 `(text, confidence)`（bench `_ctc_decode`）。

    规则：argmax → 去 blank（index 0）→ 去连续重复 → 取保留帧概率均值。
    `characters` 约定 `["blank"] + 字典字符 + [" "]`。
    """
    import numpy as np  # noqa: PLC0415

    probs = np.asarray(probs)
    if probs.ndim == 3:
        probs = probs[0]
    if probs.ndim != 2 or probs.shape[0] == 0:
        return "", 0.0
    idx = np.argmax(probs, axis=1)
    conf = probs[np.arange(len(idx)), idx]
    kept: list[int] = []
    for i, k in enumerate(idx):
        if k != 0 and not (i > 0 and k == idx[i - 1]):
            kept.append(i)
    if not kept:
        return "", 0.0
    text = "".join(characters[int(idx[i])] for i in kept if int(idx[i]) < len(characters))
    return text, float(conf[kept].mean())


# ---------------------------------------------------------------------------
# 块内行排序 / 合并
# ---------------------------------------------------------------------------
def _line_rect(line: dict[str, Any]) -> dict[str, float]:
    """行框 → 轴对齐矩形与中心；`box` 接受 4 个 `[x,y]` 或 `bbox` `[x0,y0,x1,y1]`。"""
    pts = line.get("box")
    xs: list[float] = []
    ys: list[float] = []
    if pts is not None and len(pts) > 0:
        if isinstance(pts[0], (list, tuple)):
            for p in pts:
                xs.append(float(p[0]))
                ys.append(float(p[1]))
        else:  # 兼容扁平 8 浮点 [x0,y0,x1,y1,...]
            for i in range(0, min(len(pts), 8) - 1, 2):
                xs.append(float(pts[i]))
                ys.append(float(pts[i + 1]))
    if not xs and line.get("bbox") is not None and len(line["bbox"]) >= 4:
        x0, y0, x1, y1 = (float(v) for v in line["bbox"][:4])
        xs, ys = [x0, x1], [y0, y1]
    if not xs:
        return {"x0": 0.0, "y0": 0.0, "x1": 0.0, "y1": 0.0, "w": 0.0, "h": 0.0, "cx": 0.0, "cy": 0.0}
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    return {
        "x0": x0,
        "y0": y0,
        "x1": x1,
        "y1": y1,
        "w": max(0.0, x1 - x0),
        "h": max(0.0, y1 - y0),
        "cx": (x0 + x1) / 2.0,
        "cy": (y0 + y1) / 2.0,
    }


def classify_vertical(lines: Sequence[dict[str, Any]]) -> bool:
    """由行框判断是否竖排：高瘦行占多数 → 竖排；全为方块行时看中心点铺开方向。"""
    rects = [_line_rect(line) for line in lines]
    if not rects:
        return False
    tall = sum(1 for r in rects if r["h"] > 1.2 * r["w"])
    wide = sum(1 for r in rects if r["w"] > 1.2 * r["h"])
    if tall != wide:
        return tall > wide
    if len(rects) == 1:
        return rects[0]["h"] > rects[0]["w"]
    xs = [r["cx"] for r in rects]
    ys = [r["cy"] for r in rects]
    return (max(ys) - min(ys)) > 1.2 * (max(xs) - min(xs))


def _group_columns(items: list[int], rects: dict[int, dict[str, float]]) -> list[list[int]]:
    """竖排：按 x 重叠聚成列（右 → 左），列内按 y 升序（上 → 下）。"""
    ordered = sorted(items, key=lambda i: (-rects[i]["cx"], rects[i]["cy"]))
    groups: list[dict[str, Any]] = []
    for i in ordered:
        r = rects[i]
        placed = False
        for g in groups:
            overlap = min(g["x1"], r["x1"]) - max(g["x0"], r["x0"])
            denom = max(1e-6, min(g["x1"] - g["x0"], r["w"]))
            if overlap / denom >= 0.5:
                g["items"].append(i)
                g["x0"] = min(g["x0"], r["x0"])
                g["x1"] = max(g["x1"], r["x1"])
                placed = True
                break
        if not placed:
            groups.append({"x0": r["x0"], "x1": r["x1"], "items": [i]})
    groups.sort(key=lambda g: -((g["x0"] + g["x1"]) / 2.0))
    out: list[list[int]] = []
    for g in groups:
        g["items"].sort(key=lambda i: (rects[i]["cy"], rects[i]["cx"]))
        out.append(list(g["items"]))
    return out


def _group_rows(items: list[int], rects: dict[int, dict[str, float]]) -> list[list[int]]:
    """横排：按 y 重叠聚成行（上 → 下），行内按 x 升序（左 → 右）。"""
    ordered = sorted(items, key=lambda i: (rects[i]["cy"], rects[i]["cx"]))
    groups: list[dict[str, Any]] = []
    for i in ordered:
        r = rects[i]
        placed = False
        for g in groups:
            overlap = min(g["y1"], r["y1"]) - max(g["y0"], r["y0"])
            denom = max(1e-6, min(g["y1"] - g["y0"], r["h"]))
            if overlap / denom >= 0.5:
                g["items"].append(i)
                g["y0"] = min(g["y0"], r["y0"])
                g["y1"] = max(g["y1"], r["y1"])
                placed = True
                break
        if not placed:
            groups.append({"y0": r["y0"], "y1": r["y1"], "items": [i]})
    groups.sort(key=lambda g: ((g["y0"] + g["y1"]) / 2.0))
    out: list[list[int]] = []
    for g in groups:
        g["items"].sort(key=lambda i: (rects[i]["cx"], rects[i]["cy"]))
        out.append(list(g["items"]))
    return out


def order_lines(
    lines: Sequence[dict[str, Any]],
) -> tuple[list[int], list[list[int]], bool]:
    """给行排序（仅非空文本行）。返回 `(order, groups, vertical)`。

    * `order`：输入下标的阅读顺序（已扁平）；
    * `groups`：阅读单位（横排=行，竖排=列），元素是输入下标，已按阅读顺序；
    * `vertical`：是否按竖排处理。
    """
    items = [i for i, line in enumerate(lines) if str(line.get("text", "")).strip()]
    if not items:
        return [], [], False
    rects = {i: _line_rect(lines[i]) for i in items}
    vertical = classify_vertical([lines[i] for i in items])
    groups = (
        _group_columns(items, rects) if vertical else _group_rows(items, rects)
    )
    order = [i for group in groups for i in group]
    return order, groups, vertical


def merge_lines(
    lines: Sequence[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]], bool]:
    """块内 det 行 → 单条原文（阅读顺序）。

    规则（写进报告）：
    * **竖排**（高瘦行占多数）：按列 **右 → 左**；同列内 **上 → 下**；
      同列的多段 det 片段视为同一竖列，**直接拼接**（日文竖排无空格）；列与列之间 `\\n`。
    * **横排**：按行 **上 → 下**，行内 **左 → 右**；同行相邻框水平间隙 > 0.8×行高时补一个空格，
      否则直接拼接（CJK 行被 det 切成多段时不多出空格）；行与行之间 `\\n`。
    * 空文本行（含纯空白）不进入合并结果、也不进入返回的 `lines`（`detected_lines` 另计）。
    * 用 `\\n` 保留视觉换行：下游翻译/校对能区分行，需要时可自行折叠空白。
    """
    order, groups, vertical = order_lines(lines)
    ordered = [lines[i] for i in order]
    pos = {idx: n for n, idx in enumerate(order)}
    parts: list[str] = []
    for group in groups:
        g = [pos[i] for i in group]
        if not g:
            continue
        if vertical:
            parts.append("".join(str(ordered[i]["text"]) for i in g))
        else:
            buf: list[str] = [str(ordered[g[0]]["text"])]
            for prev, cur in zip(g, g[1:]):
                ra = _line_rect(ordered[prev])
                rb = _line_rect(ordered[cur])
                gap = rb["x0"] - ra["x1"]
                if gap > 0.8 * max(ra["h"], rb["h"], 1.0):
                    buf.append(" ")
                buf.append(str(ordered[cur]["text"]))
            parts.append("".join(buf))
    return "\n".join(parts), ordered, vertical


# ---------------------------------------------------------------------------
# 注音（ruby / furigana）行过滤（task-225）
# ---------------------------------------------------------------------------
#: 假名注音 = 明显小于「邻近主行」、文本几乎全假名、紧贴主行右侧（竖排）或上方（横排）。
#: 不按全页中位行高做阈值：竖排行的「高」随列长变化（单个「ね」高 44、整列「寝なさーい！！」高 335），
#: 因此统一用 **min(宽,高) = 行厚** 作为字号代理，并与邻近主行逐一比较。
RUBY_MAX_SIZE_RATIO = 0.80
RUBY_MIN_SLOT_OVERLAP = 0.20
RUBY_V_X_OVERLAP = 0.10
RUBY_V_Y_OVERLAP = 0.60
RUBY_V_CENTER_MARGIN = 0.35
#: task-253（neko-accuracy P0）：竖排 ruby 常被 det 框成与主行**刚好贴边/留极小间隙**的窄列
#: （`びしょうじょ` gap=0px、`き` gap=0px 仅 1px x 重叠 → 原 x 重叠门 10% 永远达不到）。
#: 竖排锚点放宽为「x 重叠 ≥10% **或** 贴边小间隙 gap_x = max(0, rr.x0 − ar.x1) ≤ GAP_RATIO×主行宽（下限 2px）」；
#: 中心距限制同口径按 gap 放宽（原 `cx − ar.x1 ≤ margin×w` 放不进 0 重叠的贴边）。
#: 只动竖排分支（横排仍有 60% x 重叠要求）；其它条件不变：kana-only、size_ratio<0.80、y 重叠≥60%、
#: cx 在主行右侧、非假名槽重叠 ≥0.20。
RUBY_V_GAP_RATIO = 0.25
RUBY_V_GAP_MIN_PX = 2.0
RUBY_H_X_OVERLAP = 0.60
RUBY_H_MAX_GAP = 0.08
RUBY_H_CENTER_MARGIN = 0.40

_KANA_RANGES: tuple[tuple[int, int], ...] = (
    (0x3040, 0x309F),  # 平假名
    (0x30A0, 0x30FF),  # 片假名（含 ー・）
    (0x31F0, 0x31FF),  # 片假名扩展（小假名）
)
#: 注音里可出现的少量标点/符号
_RUBY_PUNCT = set("ー・…‥〜～！？!?、。，．.,「」『』（）()「」゛゜")


def _is_kana_any(ch: str) -> bool:
    code = ord(ch)
    return any(lo <= code <= hi for lo, hi in _KANA_RANGES)


def _is_kana_letter(ch: str) -> bool:
    """真正的假名文字（不含 ー・ 与标点）。"""
    return _is_kana_any(ch) and ch not in {"ー", "・"}


def _is_kana_only(text: Any) -> bool:
    """「几乎全是假名」：仅假名/ー・/少量标点/空白，且至少含一个假名文字。"""
    s = str(text or "").strip()
    if not s:
        return False
    has_letter = False
    for ch in s:
        if ch.isspace():
            continue
        if _is_kana_any(ch) or ch in _RUBY_PUNCT:
            if _is_kana_letter(ch):
                has_letter = True
            continue
        return False
    return has_letter


def _non_kana_slots(text: str) -> list[int]:
    """主行里「非假名」字符槽（汉字 / 拉丁 / 数字）的下标；注音应贴在这些字符旁。"""
    return [
        i
        for i, ch in enumerate(text)
        if not (ch.isspace() or _is_kana_any(ch) or ch in _RUBY_PUNCT)
    ]


def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _slot_overlap(
    r0: float, r1: float, a0: float, a1: float, text: str, slots: Sequence[int]
) -> float:
    """小行沿阅读轴与主行「非假名字符槽」的最大重叠比例（0..1）。"""
    length = r1 - r0
    if length <= 0 or not slots or not text:
        return 0.0
    span = a1 - a0
    n = len(text)
    best = 0.0
    for k in slots:
        s0 = a0 + span * k / n
        s1 = a0 + span * (k + 1) / n
        best = max(best, _overlap(r0, r1, s0, s1) / length)
    return best


def _ruby_anchor_for(
    index: int,
    lines: Sequence[dict[str, Any]],
    rects: Sequence[dict[str, float]],
) -> dict[str, Any] | None:
    """为一条 kana-only 行寻找「可解释为注音」的邻近主行；返回最佳证据或 None。"""
    rr = rects[index]
    r_size = min(rr["w"], rr["h"])
    if r_size <= 0:
        return None
    best: dict[str, Any] | None = None
    for j, anchor in enumerate(lines):
        if j == index:
            continue
        a_text = str(anchor.get("text", ""))
        if not a_text.strip() or _is_kana_only(a_text):
            continue
        slots = _non_kana_slots(a_text)
        if not slots:
            continue
        ar = rects[j]
        a_size = min(ar["w"], ar["h"])
        if a_size <= 0:
            continue
        ratio = r_size / a_size
        if ratio >= RUBY_MAX_SIZE_RATIO:
            continue
        xov = _overlap(rr["x0"], rr["x1"], ar["x0"], ar["x1"])
        yov = _overlap(rr["y0"], rr["y1"], ar["y0"], ar["y1"])
        orientation: str | None = None
        slot_overlap = 0.0
        # 竖排：假名小列贴在主行右侧（cx 略大于主行中心），沿 y 与主行重叠
        gap_x = max(0.0, rr["x0"] - ar["x1"])  # ruby 左缘 − 主行右缘（贴边=0）
        if (
            rr["w"] > 0
            and rr["h"] > 0
            and rr["cx"] > ar["cx"]
            and (
                xov / rr["w"] >= RUBY_V_X_OVERLAP
                or gap_x <= max(RUBY_V_GAP_RATIO * ar["w"], RUBY_V_GAP_MIN_PX)
            )
            and yov / rr["h"] >= RUBY_V_Y_OVERLAP
            and (rr["x0"] - ar["x1"]) <= max(
                RUBY_V_CENTER_MARGIN * ar["w"], RUBY_V_GAP_MIN_PX
            )
        ):
            slot_overlap = _slot_overlap(rr["y0"], rr["y1"], ar["y0"], ar["y1"], a_text, slots)
            if slot_overlap >= RUBY_MIN_SLOT_OVERLAP:
                orientation = "vertical"
        if orientation is None:
            # 横排：假名小行贴在主行上方，沿 x 与主行重叠
            gap = ar["y0"] - rr["y1"]
            if (
                rr["w"] > 0
                and rr["cy"] < ar["cy"]
                and xov / rr["w"] >= RUBY_H_X_OVERLAP
                and gap <= max(RUBY_H_MAX_GAP * ar["h"], 1.0)
                and (ar["y0"] - rr["cy"]) <= RUBY_H_CENTER_MARGIN * ar["h"]
            ):
                slot_overlap = _slot_overlap(
                    rr["x0"], rr["x1"], ar["x0"], ar["x1"], a_text, slots
                )
                if slot_overlap >= RUBY_MIN_SLOT_OVERLAP:
                    orientation = "horizontal"
        if orientation is None:
            continue
        candidate = {
            "anchor": {
                "index": j,
                "text": a_text,
                "bbox": [int(round(ar["x0"])), int(round(ar["y0"])), int(round(ar["x1"])), int(round(ar["y1"]))],
                "size": round(a_size, 2),
            },
            "orientation": orientation,
            "size_ratio": round(ratio, 3),
            "slot_overlap": round(slot_overlap, 3),
        }
        if best is None or (candidate["slot_overlap"], -candidate["size_ratio"]) > (
            best["slot_overlap"],
            -best["size_ratio"],
        ):
            best = candidate
    return best


def filter_ruby_lines(
    lines: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """过滤注音行（task-225）。返回 `(kept, dropped)`，不修改入参。

    只丢「kana-only 小行 + 邻近明显更大的主行 + 紧贴主行右侧（竖排）/上方（横排）
    + 落在主行非假名字符槽旁」的行；否则保留（短假名台词「うん」「えっ」、同一行的
    小字台词、没有主行可对照的 kana 行都受保护）。

    `dropped[*]` = 原行字段 + `reason("ruby_small_kana")`, `original_index`, `size`,
    `size_ratio`, `orientation("vertical"|"horizontal")`, `slot_overlap`,
    `anchor{index,text,bbox,size}`，便于留证/未来转真 ruby。
    """
    rects = [_line_rect(line) for line in lines]
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for i, line in enumerate(lines):
        if not _is_kana_only(line.get("text", "")):
            kept.append(line)
            continue
        anchor = _ruby_anchor_for(i, lines, rects)
        if anchor is None:
            kept.append(line)
            continue
        entry = dict(line)
        entry.update(
            {
                "reason": "ruby_small_kana",
                "original_index": i,
                "size": round(min(rects[i]["w"], rects[i]["h"]), 2),
                "size_ratio": anchor["size_ratio"],
                "orientation": anchor["orientation"],
                "slot_overlap": anchor["slot_overlap"],
                "anchor": anchor["anchor"],
            }
        )
        dropped.append(entry)
    return kept, dropped


__all__ = [
    "REC_BASE_W",
    "REC_IMG_H",
    "RUBY_H_CENTER_MARGIN",
    "RUBY_H_MAX_GAP",
    "RUBY_H_X_OVERLAP",
    "RUBY_MAX_SIZE_RATIO",
    "RUBY_MIN_SLOT_OVERLAP",
    "RUBY_V_CENTER_MARGIN",
    "RUBY_V_GAP_MIN_PX",
    "RUBY_V_GAP_RATIO",
    "RUBY_V_X_OVERLAP",
    "RUBY_V_Y_OVERLAP",
    "box_score_fast",
    "boxes_from_bitmap",
    "classify_vertical",
    "ctc_decode",
    "filter_ruby_lines",
    "get_mini_boxes",
    "get_rotate_crop_image",
    "merge_lines",
    "order_lines",
    "resize_norm_rec",
    "unclip",
]
