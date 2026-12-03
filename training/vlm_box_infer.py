# -*- coding: utf-8 -*-
"""单图 VLM API 标框推理原语（全四级 M1 版面 / M2 选择区 / M3 大题 / M4 细框 + Few-Shot 参考图 + 锚点提示）。

被以下三处统一复用：
1. training/vlm_prelabel.py：训练库批量离线补标
2. apps/workbench/state_routing.py：工作台 Step 3 状态树单图探测与批量增量 API 标框蒸馏
3. apps/review/store_recognize.py：8904 审校页「选中父框 → 一键调用下一级 API 标框」
"""
from __future__ import annotations

import base64
import inspect
import io
import json
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw, ImageFont

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.api_pricing import lookup_model_price  # noqa: E402
from engine.paths import ROOT  # noqa: E402
from engine.vlm_client import load_vlm_config, tolerant_json  # noqa: E402

M1_PROMPT = """你是中小学试卷整页版面切分标注助手。请在这张完整试卷页面上标出所需的一级版面区块：
1. **identity（姓名学号区，cls=0）**：包含姓名、学号、考号、准考证号、班级条形码等考生身份信息的区块。
2. **choice_zone（选择题区，cls=1）**：集中排列客观选择题（如 `[A][B][C][D]` 涂卡行或选项框）的大区块。
3. **fill_zone（非选答题区，cls=4）**：集中排列填空题、实验探究题、简答/计算题等主观解答的大区块。
   - **重要领域规则**：纯「作图题」区域（无常规填空横线/解答大题结构）默认不标为 `fill_zone`，不要误将试卷页眉页脚或纯空白边标入。

【坐标与输出格式】
- 坐标系：相对当前图像宽高归一化到 `[0, 1000]` 整数，严格 `[x1, y1, x2, y2]`（左, 上, 右, 下）。
- 只返回合法 JSON，不要包含多余解释：
{"identity":[[x1,y1,x2,y2]],"choice_zone":[[x1,y1,x2,y2]],"fill_zone":[[x1,y1,x2,y2]]}"""

M2_PROMPT = """你是中小学试卷选择题区精细标注助手。输入是一张「选择题区」裁图，请你标出区域内所有的：
1. **q_num（题号，cls=2）**：每一道选择题左侧的印刷题号（如 `1`、`2.`、`10` 等），紧贴数字本身。
2. **option（选项/涂黑行，cls=3）**：紧跟在题号右侧对应的整行选项框（包含 `[A][B][C][D]` 及填涂黑块，左右贴合整行选项，上下完整包住选项框）。
   - **重要配对原则**：每一道选择题的 `q_num` 与 `option` 应严格 1:1 成对存在，不要把两行选项合成一个框，也不要遗漏未涂黑的空白选项行。

【坐标与输出格式】
- 坐标系：相对当前图像宽高归一化到 `[0, 1000]` 整数，严格 `[x1, y1, x2, y2]`（左, 上, 右, 下）。
- 只返回合法 JSON，不要包含多余解释：
{"q_num":[[x1,y1,x2,y2]],"option":[[x1,y1,x2,y2]]}"""

M3_BLOCK_ONLY_PROMPT = """你是试卷大题区域标注助手。请在这张“填空/实验/作图解答区”裁图中，标出每一道独立大题的**完整范围框 (block)**（不需要单独标大题号）。

【标注规范】
1. 一道大题 = 一个独立的矩形框（block）：
   - 必须以该大题的大题号（如“13.”、“20.”、“四、”）左上角为起点，向下、向右完整包住属于这道大题的**全部内容**：包括题目序号、全部小题号（如(1)(2)(3)...）、提示文字、全部横线、所有手写解答，以及属于该题的右侧/下方电路图或实验图。
   - 严禁漏掉右侧的跨栏填空或附图（例如第23题右侧若配有电路实物图，第23题的 block 必须向右扩到完整包住该电路图）。
   - 如果同一页有多道大题竖向排列或同一行左右并排多道大题，**每道大题必须各自单独成框**，绝不能把多道大题合成一个大框。
   - 若题目横线空白没写字，上方也要适当向上留出半行作答空间，下边界紧贴横线下方。

【坐标与输出格式】
- 坐标系：相对当前图像宽高归一化到 `[0, 1000]` 整数，严格 `[x1, y1, x2, y2]`（左, 上, 右, 下）。
- 只返回合法 JSON，不要包含多余解释：
{"blocks":[{"q":"题号","box":[x1,y1,x2,y2]}]}"""

M3_BLOCK_NUM_PROMPT = M3_BLOCK_ONLY_PROMPT.replace(
    "（不需要单独标大题号）。",
    "，同时标出每道大题的外层大题号框 (num_box)。\n   - **重要**：`num_box` 只能紧贴外层大题题号（如 `13.`、`20.`、`21.`），**严禁把 `(1)`、`(2)`、`①` 等内层小题号框进 `num_box`**。",
).replace(
    '{"blocks":[{"q":"题号","box":[x1,y1,x2,y2]}]}',
    '{"blocks":[{"q":"题号","box":[x1,y1,x2,y2],"num_box":[x1,y1,x2,y2]}]}',
)

M3_NUM_ONLY_PROMPT = """你是试卷大题号定位助手。请在这张「非选答题区」裁图中，仅标出每一道独立大题的外层大题题号框（`num_boxes`，如 `13.`、`14.`、`20.`、`21.`）。
- **严禁**把 `(1)`、`(2)`、`①` 等内层小题号框进去。
- 每个框紧贴外层大题号数字与句点。

【坐标与输出格式】
- 坐标系：相对当前图像宽高归一化到 `[0, 1000]` 整数，严格 `[x1, y1, x2, y2]`（左, 上, 右, 下）。
- 只返回合法 JSON，不要包含多余解释：
{"num_boxes":[[x1,y1,x2,y2]]}"""

M3_GRID_NOTE = (
    "\n\n【坐标网格读数说明】\n"
    "图片上叠加了半透明的 `0~1000` 青色参考坐标网格：每 `100` 单位一条线（`200/400/600/800` 为主线并标刻度），"
    "顶边标注 X 刻度、右边标注 Y 刻度。请先对照刻度读出每个目标完整范围，再输出 JSON。"
)

M4_PROMPT = """你是中小学试卷单题精细框标注助手。输入是一道独立填空/实验大题的裁图，请你标出图内所有的：
1. **sub_no（小题号）**：题中属于各小问的前缀序号，例如 `(1)`、`(2)`、`（3）`、`①`、`②`、`Ⅰ.` 等印刷序号。多个连续括号或紧连分值标记（如 `(2)(2分)`）可按自然前导标注；若整道题没有任何小问序号，则 `sub_no` 输出空列表。注意：**不要把大题题号（如 `13.`、`21.`）当成 `sub_no`**，也不要漏掉紧贴横线左侧的小题号。
2. **blank（填空行/作答格）**：每一个供学生填写答案的横线/括号空位及其对应上方手写区。
   - **重要包框规范**：`blank` 框**底边必须紧贴或略微包住下方的印刷横线**，**上边及左右必须完整包住该空上方的手写文字/算式**。
   - **空白/划改横线防压扁**：若是空白未作答或被划掉重写的横线，绝不能把 `blank` 框压成一条极扁的细线，必须以横线为底边、按正常书写行高向上预留约半行~一行的完整作答高度，左右贴合横线两端。
   - 若一道小题同一行有 2 条独立横线（两个填空），应分别标为 2 个独立 `blank` 框；若多行长答共用多条换行横线，按每条横线/填写行独立划分。

【坐标与输出格式】
- 坐标系：相对输入图像宽高归一化到 `[0, 1000]` 整数，严格 `[x1, y1, x2, y2]`（`左, 上, 右, 下`）。
- 只返回合法 JSON，不要输出多余说明：
{"sub_no":[[x1,y1,x2,y2],...],"blank":[[x1,y1,x2,y2],...]}"""


def _font(size: int = 12):
    for fp in (r"C:\Windows\Fonts\msyhbd.ttc", r"C:\Windows\Fonts\consolab.ttf", r"C:\Windows\Fonts\msyh.ttc"):
        if Path(fp).is_file():
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                pass
    return ImageFont.load_default()


def pad_thin_crop_bounds(
    box: list[float] | tuple[float, float, float, float],
    page_w: int,
    page_h: int,
    *,
    min_h: int = 38,
    pad_top_ratio: float = 0.0,
    pad_x: int = 4,
    pad_bottom: int = 4,
    bounds: tuple[int, int, int, int] | None = None,
) -> tuple[int, int, int, int]:
    """为极窄单行大题框（如空白单行填空高 18~24px）向上适度补白，避免切图压扁或被过滤。"""
    lim_x1, lim_y1, lim_x2, lim_y2 = bounds if bounds is not None else (0, 0, int(page_w), int(page_h))
    lim_x1 = max(0, int(lim_x1))
    lim_y1 = max(0, int(lim_y1))
    lim_x2 = min(int(page_w), int(lim_x2))
    lim_y2 = min(int(page_h), int(lim_y2))

    x1, y1, x2, y2 = [float(v) for v in box]
    ix1 = max(lim_x1, int(round(x1)) - max(0, int(pad_x)))
    ix2 = min(lim_x2, int(round(x2)) + max(0, int(pad_x)))
    iy1 = max(lim_y1, int(round(y1)))
    iy2 = min(lim_y2, int(round(y2)) + max(0, int(pad_bottom)))

    cur_h = iy2 - iy1
    extra_top = int(round(cur_h * max(0.0, float(pad_top_ratio))))
    if cur_h < min_h:
        extra_top = max(extra_top, min_h - cur_h)
    if extra_top > 0:
        iy1 = max(lim_y1, iy1 - extra_top)
        if iy2 - iy1 < min_h:
            iy2 = min(lim_y2, iy1 + min_h)
    return ix1, iy1, ix2, iy2


def _render_grid_bytes(im: Image.Image) -> bytes:
    base = im.convert("RGBA")
    w, h = base.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font_edge = _font(max(10, min(14, w // 52)))
    font_cross = _font(max(9, min(12, w // 64)))
    for v in range(100, 1000, 100):
        major = (v % 200 == 0)
        col = (2, 132, 199, 120) if major else (56, 189, 248, 65)
        lw = 2 if major else 1
        px, py = round(v * w / 1000.0), round(v * h / 1000.0)
        draw.line([(px, 0), (px, h)], fill=col, width=lw)
        draw.line([(0, py), (w, py)], fill=col, width=lw)
        lbl = str(v)
        tb = draw.textbbox((0, 0), lbl, font=font_edge)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        bx = max(1, min(w - tw - 5, px - tw // 2 - 2))
        draw.rectangle([bx, 1, bx + tw + 4, 1 + th + 3], fill=(224, 242, 254, 185))
        draw.text((bx + 2, 1), lbl, fill=(3, 105, 161, 240), font=font_edge)
        by = max(1, min(h - th - 5, py - th // 2 - 2))
        rx = max(1, w - tw - 6)
        draw.rectangle([rx, by, rx + tw + 4, by + th + 3], fill=(224, 242, 254, 185))
        draw.text((rx + 2, by + 1), lbl, fill=(3, 105, 161, 240), font=font_edge)
    for xv in (200, 400, 600, 800):
        for yv in (200, 400, 600, 800):
            px, py = round(xv * w / 1000.0), round(yv * h / 1000.0)
            draw.ellipse([px - 2, py - 2, px + 2, py + 2], fill=(2, 132, 199, 130))
            draw.text((px + 3, py + 1), f"{xv},{yv}", fill=(3, 105, 161, 140), font=font_cross)
    buf = io.BytesIO()
    Image.alpha_composite(base, overlay).convert("RGB").save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _raw_jpeg_bytes(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _box_1000_to_yolo(raw_box, cls_id: int, w: int, h: int, *, min_blank_px_h: float = 0.0) -> list[float] | None:
    if isinstance(raw_box, dict):
        raw_box = raw_box.get("box") or raw_box.get("bbox")
    if isinstance(raw_box, list) and len(raw_box) == 1 and isinstance(raw_box[0], list):
        raw_box = raw_box[0]
    if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
        return None
    try:
        vals = [float(v) for v in raw_box]
    except (TypeError, ValueError):
        return None
    if all(0.0 <= v <= 1.05 for v in vals) and any(0 < v < 1 for v in vals):
        vals = [v * 1000.0 for v in vals]
    elif max(vals) > 1005:
        vals = [vals[0] / max(1, w) * 1000.0, vals[1] / max(1, h) * 1000.0, vals[2] / max(1, w) * 1000.0, vals[3] / max(1, h) * 1000.0]
    x1, y1, x2, y2 = vals
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1
    x1, x2 = max(0.0, min(1000.0, x1)), max(0.0, min(1000.0, x2))
    y1, y2 = max(0.0, min(1000.0, y1)), max(0.0, min(1000.0, y2))
    if x2 - x1 < 4.0 or y2 - y1 < 3.0:
        return None
    if min_blank_px_h > 0 and h >= 36:
        cur_px_h = (y2 - y1) / 1000.0 * h
        if cur_px_h < min_blank_px_h:
            target_norm_h = min(900.0, (min_blank_px_h / max(1.0, float(h))) * 1000.0)
            y1 = max(0.0, y2 - target_norm_h)
            if y2 - y1 < target_norm_h:
                y2 = min(1000.0, y1 + target_norm_h)
    if y2 - y1 < 6.0 and min_blank_px_h <= 0:
        return None
    cx = round((x1 + x2) / 2000.0, 6)
    cy = round((y1 + y2) / 2000.0, 6)
    bw = round((x2 - x1) / 1000.0, 6)
    bh = round((y2 - y1) / 1000.0, 6)
    if bw <= 1e-4 or bh <= 1e-4:
        return None
    return [cls_id, cx, cy, bw, bh]


def _extract_json_obj(text: str):
    clean = (text or "").strip()
    if "```" in clean:
        for part in clean.split("```"):
            ps = part.strip()
            if ps.startswith("json"):
                ps = ps[4:].strip()
            if ps.startswith("{") or ps.startswith("["):
                clean = ps
                break
    parsed, _ = tolerant_json(clean)
    return parsed


def parse_vlm_prelabel_boxes(
    task: str,
    text: str,
    w: int,
    h: int,
    m3_mode: str = "block_only",
    *,
    target_classes: tuple[int, ...] | list[int] | None = None,
) -> list[list[float]]:
    parsed = _extract_json_obj(text)
    out: list[list[float]] = []
    allowed = set(int(c) for c in target_classes) if target_classes is not None else None

    def _keep(cid: int) -> bool:
        return allowed is None or cid in allowed

    if task == "m1":
        if isinstance(parsed, dict):
            for key_aliases, cid in (
                (("identity", "name_id", "姓名学号", "姓名"), 0),
                (("choice_zone", "choice", "选择题区", "选择区"), 1),
                (("fill_zone", "fill", "non_choice", "填空题区", "非选区"), 4),
            ):
                if not _keep(cid):
                    continue
                arr = None
                for ak in key_aliases:
                    if isinstance(parsed.get(ak), list):
                        arr = parsed[ak]
                        break
                for item in arr or []:
                    yb = _box_1000_to_yolo(item, cid, w, h)
                    if yb:
                        out.append(yb)
        return out

    if task == "m2":
        if isinstance(parsed, dict):
            for key_aliases, cid in (
                (("q_num", "qno", "num", "nums", "题号"), 2),
                (("option", "options", "opt", "opts", "选项", "涂黑"), 3),
            ):
                if not _keep(cid):
                    continue
                arr = None
                for ak in key_aliases:
                    if isinstance(parsed.get(ak), list):
                        arr = parsed[ak]
                        break
                for item in arr or []:
                    yb = _box_1000_to_yolo(item, cid, w, h)
                    if yb:
                        out.append(yb)
        return out

    if task == "m4":
        if isinstance(parsed, dict):
            for key_aliases, cid, min_h_px in (
                (("sub_no", "subno", "sub", "小题号"), 7, 0.0),
                (("blank", "blanks", "填空", "填空行"), 9, 20.0),
            ):
                if not _keep(cid):
                    continue
                arr = None
                for ak in key_aliases:
                    if isinstance(parsed.get(ak), list):
                        arr = parsed[ak]
                        break
                for item in arr or []:
                    yb = _box_1000_to_yolo(item, cid, w, h, min_blank_px_h=min_h_px)
                    if yb:
                        out.append(yb)
        return out

    if task == "m3":
        if isinstance(parsed, dict):
            for ak in ("num_boxes", "num_box", "qno_boxes", "大题号"):
                if isinstance(parsed.get(ak), list) and _keep(6):
                    for item in parsed[ak]:
                        b6 = _box_1000_to_yolo(item, 6, w, h)
                        if b6:
                            out.append(b6)
        arr = parsed.get("blocks") if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
        if not arr and isinstance(parsed, dict):
            arr = parsed.get("items") or []
        for it in arr or []:
            if not isinstance(it, dict):
                continue
            if _keep(5):
                b5 = _box_1000_to_yolo(it.get("box") or it.get("block"), 5, w, h)
                if b5:
                    out.append(b5)
            want_num = _keep(6) and (m3_mode != "block_only" or (allowed is not None and 6 in allowed))
            if want_num and it.get("num_box"):
                b6 = _box_1000_to_yolo(it.get("num_box"), 6, w, h)
                if b6:
                    out.append(b6)
        return out

    raise ValueError(f"VLM 预标注暂仅支持 m1 / m2 / m3 / m4（当前收到：{task}）")


def yolo_to_pixel_boxes(
    yboxes: list[list[float]],
    w: int,
    h: int,
    *,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    source: str = "vlm_api",
    verified: bool = False,
    model: str = "",
) -> list[dict]:
    """将局部归一 YOLO 框映射为整页像素框字典（与 results.json 格式完全兼容）。"""
    out: list[dict] = []
    for yb in yboxes or []:
        if len(yb) != 5:
            continue
        cid = int(yb[0])
        cx, cy, bw, bh = float(yb[1]), float(yb[2]), float(yb[3]), float(yb[4])
        x1 = round(offset_x + (cx - bw / 2.0) * w, 1)
        y1 = round(offset_y + (cy - bh / 2.0) * h, 1)
        x2 = round(offset_x + (cx + bw / 2.0) * w, 1)
        y2 = round(offset_y + (cy + bh / 2.0) * h, 1)
        if x2 - x1 < 2.0 or y2 - y1 < 2.0:
            continue
        stage = (
            "m1" if cid in (0, 1, 4)
            else ("m2" if cid in (2, 3) else ("m3" if cid in (5, 6) else ("m4" if cid in (7, 9) else "")))
        )
        rec = {
            "cls": cid,
            "box": [x1, y1, x2, y2],
            "stage": stage,
            "conf": 0.92,
            "source": source,
            "verified": bool(verified),
        }
        if model:
            rec["model"] = model
        out.append(rec)
    return out


def build_vlm_messages(
    system_prompt: str,
    user_text: str,
    image_bytes: bytes,
    *,
    few_shot_examples: list[dict] | None = None,
) -> list[dict]:
    """组装 OpenAI 兼容多轮消息（同版面 Few-Shot 前缀完全确定性，自动命中服务端 Prefix Cache）。"""
    messages: list[dict] = [{"role": "system", "content": system_prompt}]
    for idx, ex in enumerate(few_shot_examples or [], 1):
        raw_ex = ex.get("image_bytes")
        ans_ex = str(ex.get("assistant_json") or "").strip()
        if not raw_ex or not ans_ex:
            continue
        ex_b64 = base64.b64encode(raw_ex).decode("ascii")
        messages.append({
            "role": "user",
            "content": [
                {"type": "text", "text": f"参考示范图 {idx}：请严格按照规范标注并只输出 JSON："},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{ex_b64}"}},
            ],
        })
        messages.append({"role": "assistant", "content": ans_ex})

    b64 = base64.b64encode(image_bytes).decode("ascii")
    messages.append({
        "role": "user",
        "content": [
            {"type": "text", "text": user_text},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ],
    })
    return messages


def _estimate_stream_tokens(text: str) -> int:
    """流式输出在服务端返回最终 usage 前的轻量 token 估算。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, int(round(cjk * 1.15 + other / 3.2)))


def _stream_vlm_transport(
    cfg: dict,
    system_prompt: str,
    user_text: str,
    image_bytes: bytes,
    timeout: float = 90.0,
    *,
    few_shot_examples: list[dict] | None = None,
    on_delta: Callable[[dict], None] | None = None,
    stream_iter: Callable[[dict], Any] | None = None,
) -> dict:
    """流式 VLM 传输（stream=True + include_usage），实时回调 tokens / tok_per_sec。"""
    messages = build_vlm_messages(system_prompt, user_text, image_bytes, few_shot_examples=few_shot_examples)
    payload: dict = {
        "model": cfg["model"],
        "stream": True,
        "stream_options": {"include_usage": True},
        "temperature": 0.0,
        "max_tokens": 1024,
        "messages": messages,
    }
    if cfg.get("provider") == "doubao" or "volces.com" in cfg.get("endpoint", ""):
        payload["thinking"] = {"type": "disabled"}

    def _emit(ev: dict):
        if on_delta:
            try:
                on_delta(ev)
            except Exception:
                pass

    def _iter_objs():
        if stream_iter is not None:
            yield from stream_iter(payload)
            return
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            cfg["endpoint"],
            body,
            {
                "Authorization": "Bearer " + cfg["api_key"],
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "User-Agent": "AutoGradePrelabel/1.0",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in ctype and "application/json" in ctype:
                yield json.loads(resp.read().decode("utf-8", errors="replace"))
                return
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        yield json.loads(data_str)
                    except json.JSONDecodeError:
                        continue

    t_req = time.monotonic()
    t_first: float | None = None
    last_emit = 0.0
    chunks: list[str] = []
    usage_out: dict = {}
    exact_completion: int | None = None

    _emit({"stage": "connecting", "tokens": 0, "tok_per_sec": 0.0, "elapsed_s": 0.0})

    for obj in _iter_objs():
        if not isinstance(obj, dict):
            continue
        u = obj.get("usage")
        if isinstance(u, dict) and u:
            usage_out = u
            if u.get("completion_tokens") is not None:
                try:
                    exact_completion = int(u["completion_tokens"])
                except (TypeError, ValueError):
                    pass
        choices = obj.get("choices") or []
        delta_txt = ""
        if choices and isinstance(choices[0], dict):
            c0 = choices[0]
            delta = c0.get("delta")
            if isinstance(delta, dict) and delta.get("content"):
                delta_txt = str(delta["content"])
            elif isinstance(c0.get("message"), dict) and c0["message"].get("content"):
                delta_txt = str(c0["message"]["content"])
        if not delta_txt:
            continue
        now_m = time.monotonic()
        if t_first is None:
            t_first = now_m
        chunks.append(delta_txt)
        acc = "".join(chunks)
        est_tok = exact_completion if exact_completion is not None else _estimate_stream_tokens(acc)
        gen_dt = max(0.06, now_m - t_first)
        tps = round(est_tok / gen_dt, 1)
        if (now_m - last_emit) >= 0.08 or len(chunks) <= 3:
            last_emit = now_m
            _emit({
                "stage": "streaming",
                "delta": delta_txt,
                "tokens": est_tok,
                "tok_per_sec": tps,
                "elapsed_s": round(now_m - t_req, 2),
                "chars": len(acc),
            })

    now_end = time.monotonic()
    content = "".join(chunks)
    total_tok = exact_completion if exact_completion is not None else _estimate_stream_tokens(content)
    gen_elapsed = max(0.06, now_end - (t_first or t_req))
    final_tps = round(total_tok / gen_elapsed, 1)
    ms = round((now_end - t_req) * 1000.0, 1)
    _emit({
        "stage": "done",
        "tokens": total_tok,
        "tok_per_sec": final_tps,
        "elapsed_s": round(now_end - t_req, 2),
        "chars": len(content),
    })
    return {
        "ms": ms,
        "content": content,
        "usage": usage_out,
        "tokens": total_tok,
        "tok_per_sec": final_tps,
    }


def _default_vlm_transport(
    cfg: dict,
    system_prompt: str,
    user_text: str,
    image_bytes: bytes,
    timeout: float = 90.0,
    *,
    few_shot_examples: list[dict] | None = None,
) -> dict:
    messages = build_vlm_messages(system_prompt, user_text, image_bytes, few_shot_examples=few_shot_examples)
    payload = {
        "model": cfg["model"],
        "stream": False,
        "temperature": 0.0,
        "max_tokens": 1536,
        "messages": messages,
    }
    if cfg.get("provider") == "doubao" or "volces.com" in cfg.get("endpoint", ""):
        payload["thinking"] = {"type": "disabled"}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        cfg["endpoint"],
        body,
        {
            "Authorization": "Bearer " + cfg["api_key"],
            "Content-Type": "application/json",
            "User-Agent": "AutoGradePrelabel/1.0",
        },
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    ms = round((time.perf_counter() - t0) * 1000, 1)
    content = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
    return {"ms": ms, "content": content, "usage": data.get("usage") or {}}


def _call_transport(
    tx: Callable,
    cfg: dict,
    sys_prompt: str,
    usr_prompt: str,
    img_bytes: bytes,
    *,
    timeout: float = 90.0,
    few_shot_examples: list[dict] | None = None,
) -> dict:
    """兼容旧版 4 参自定义 mock transport 与新版带 few_shot_examples 的 transport。"""
    if tx is _default_vlm_transport:
        return _default_vlm_transport(cfg, sys_prompt, usr_prompt, img_bytes, timeout=timeout, few_shot_examples=few_shot_examples)
    try:
        sig = inspect.signature(tx)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if "few_shot_examples" in params or has_var_kw:
            return tx(cfg, sys_prompt, usr_prompt, img_bytes, few_shot_examples=few_shot_examples)
    except (TypeError, ValueError):
        pass
    return tx(cfg, sys_prompt, usr_prompt, img_bytes)


def _compute_cost_cny(usage: dict, price: dict | None) -> float:
    if not price or not usage:
        return 0.0
    p_tok = int(usage.get("prompt_tokens") or 0)
    c_tok = int(usage.get("completion_tokens") or 0)
    ch_tok = int(((usage.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0)
    in_r = float(price.get("input_per_m") or 0.0)
    out_r = float(price.get("output_per_m") or 0.0)
    ch_r = float(price.get("cache_hit_per_m") if price.get("cache_hit_per_m") is not None else in_r)
    return (max(0, p_tok - ch_tok) * in_r + ch_tok * ch_r + c_tok * out_r) / 1_000_000.0


def resolve_vlm_price(cfg: dict, root: Path = ROOT) -> dict:
    price = lookup_model_price(cfg.get("model") or "", provider=cfg.get("provider") or "", root=root)
    if not price:
        return {"input_per_m": 0.8, "output_per_m": 2.7, "cache_hit_per_m": 0.16}
    return price


def _resolve_cfg(cfg: dict | None, root: Path, transport: Callable | None) -> dict:
    if cfg is not None:
        return cfg
    if transport is not None:
        return {"provider": "mock", "model": "mock-vlm", "endpoint": "http://mock", "api_key": "mock"}
    loaded = load_vlm_config(root)
    if not loaded.get("api_key"):
        raise RuntimeError("尚未配置视觉大模型 API Key，请先在工作台顶栏「大模型 API」填写并测试连通性")
    return loaded


def _format_qno_anchors_note(qno_anchors: list[list[float]] | None, w: int, h: int) -> str:
    """将本地高置信 M3 大题号(6) 局部像素坐标格式化为 [0,1000] 锚点提示。"""
    if not qno_anchors or w <= 0 or h <= 0:
        return ""
    normed = []
    for bx in qno_anchors:
        if not isinstance(bx, (list, tuple)) or len(bx) != 4:
            continue
        x1 = max(0, min(1000, int(round(float(bx[0]) / w * 1000.0))))
        y1 = max(0, min(1000, int(round(float(bx[1]) / h * 1000.0))))
        x2 = max(0, min(1000, int(round(float(bx[2]) / w * 1000.0))))
        y2 = max(0, min(1000, int(round(float(bx[3]) / h * 1000.0))))
        normed.append([x1, y1, x2, y2])
    if not normed:
        return ""
    normed.sort(key=lambda b: (round(b[1] / 35) * 35, b[0]))
    anchors_str = json.dumps(normed, separators=(",", ":"))
    return (
        f"\n\n【本地高置信大题号锚点（共 {len(normed)} 处，0~1000 坐标）】\n"
        f"{anchors_str}\n"
        "请严格以以上大题号为起点锚点，为每一处大题号逐一框出对应的完整大题范围框（block），确保大题框与大题号 1:1 配对、不漏框、不粘连。"
    )


def infer_m1_vlm_on_image(
    im: Image.Image,
    *,
    cfg: dict | None = None,
    root: Path = ROOT,
    target_classes: tuple[int, ...] | list[int] = (0, 1, 4),
    use_grid: bool = True,
    few_shot_examples: list[dict] | None = None,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    transport: Callable | None = None,
    timeout: float = 90.0,
) -> dict:
    """对整页试卷图调用 VLM API，按勾选类别返回 M1 (0:姓名学号 / 1:选择区 / 4:非选区) 伪标注框。"""
    eff_cfg = _resolve_cfg(cfg, root, transport)
    tx = transport or _default_vlm_transport
    pw, ph = im.size
    cls_tuple = tuple(int(c) for c in (target_classes or (0, 1, 4)) if int(c) in (0, 1, 4)) or (0, 1, 4)
    cls_desc = "、".join({0: "identity(姓名学号)", 1: "choice_zone(选择区)", 4: "fill_zone(非选区)"}[c] for c in cls_tuple)
    sys_prompt = M1_PROMPT + (M3_GRID_NOTE if use_grid else "")
    usr_prompt = f"请标出下图中需要定位的版面区块：{cls_desc}（只输出 JSON）："
    img_bytes = _render_grid_bytes(im) if use_grid else _raw_jpeg_bytes(im)
    resp = _call_transport(tx, eff_cfg, sys_prompt, usr_prompt, img_bytes, timeout=timeout, few_shot_examples=few_shot_examples)
    usage = resp.get("usage") or {}
    price = resolve_vlm_price(eff_cfg, root=root)
    cost = _compute_cost_cny(usage, price)
    yboxes = parse_vlm_prelabel_boxes("m1", resp.get("content") or "", pw, ph, target_classes=cls_tuple)
    model_tag = f"vlm_api:{eff_cfg.get('model') or 'vlm'}"
    pboxes = yolo_to_pixel_boxes(
        yboxes, pw, ph,
        offset_x=offset_x, offset_y=offset_y,
        source="vlm_api", verified=False, model=model_tag,
    )
    return {
        "ok": True,
        "task": "m1",
        "target_classes": list(cls_tuple),
        "few_shot_count": len(few_shot_examples or []),
        "yolo_boxes": yboxes,
        "pixel_boxes": pboxes,
        "usage": usage,
        "cost_cny": round(cost, 6),
        "ms": float(resp.get("ms") or 0.0),
        "model": model_tag,
        "raw_content": str(resp.get("content") or ""),
    }


def infer_m2_vlm_on_image(
    im: Image.Image,
    *,
    cfg: dict | None = None,
    root: Path = ROOT,
    target_classes: tuple[int, ...] | list[int] = (2, 3),
    use_grid: bool = True,
    few_shot_examples: list[dict] | None = None,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    transport: Callable | None = None,
    timeout: float = 90.0,
) -> dict:
    """对单张 M1 选择区裁图调用 VLM API，按勾选类别返回 M2 (2:题号 / 3:选项) 伪标注框。"""
    eff_cfg = _resolve_cfg(cfg, root, transport)
    tx = transport or _default_vlm_transport
    pw, ph = im.size
    cls_tuple = tuple(int(c) for c in (target_classes or (2, 3)) if int(c) in (2, 3)) or (2, 3)
    cls_desc = "、".join({2: "q_num(题号)", 3: "option(选项/涂黑行)"}[c] for c in cls_tuple)
    sys_prompt = M2_PROMPT + (M3_GRID_NOTE if use_grid else "")
    usr_prompt = f"请标出下方选择题区中的所有 {cls_desc}，严格 1:1 对齐（只输出 JSON）："
    img_bytes = _render_grid_bytes(im) if use_grid else _raw_jpeg_bytes(im)
    resp = _call_transport(tx, eff_cfg, sys_prompt, usr_prompt, img_bytes, timeout=timeout, few_shot_examples=few_shot_examples)
    usage = resp.get("usage") or {}
    price = resolve_vlm_price(eff_cfg, root=root)
    cost = _compute_cost_cny(usage, price)
    yboxes = parse_vlm_prelabel_boxes("m2", resp.get("content") or "", pw, ph, target_classes=cls_tuple)
    model_tag = f"vlm_api:{eff_cfg.get('model') or 'vlm'}"
    pboxes = yolo_to_pixel_boxes(
        yboxes, pw, ph,
        offset_x=offset_x, offset_y=offset_y,
        source="vlm_api", verified=False, model=model_tag,
    )
    return {
        "ok": True,
        "task": "m2",
        "target_classes": list(cls_tuple),
        "few_shot_count": len(few_shot_examples or []),
        "yolo_boxes": yboxes,
        "pixel_boxes": pboxes,
        "usage": usage,
        "cost_cny": round(cost, 6),
        "ms": float(resp.get("ms") or 0.0),
        "model": model_tag,
        "raw_content": str(resp.get("content") or ""),
    }


def infer_m3_vlm_on_image(
    im: Image.Image,
    *,
    cfg: dict | None = None,
    root: Path = ROOT,
    m3_mode: str = "block_and_num",
    target_classes: tuple[int, ...] | list[int] | None = None,
    qno_anchors: list[list[float]] | None = None,
    use_grid: bool = True,
    few_shot_examples: list[dict] | None = None,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    transport: Callable | None = None,
    timeout: float = 90.0,
) -> dict:
    """对单张 M1 非选答题区裁图调用 VLM API，返回 M3 (5:大题框 / 6:大题号，支持细粒度单选与本地大题号锚点)。"""
    eff_cfg = _resolve_cfg(cfg, root, transport)
    tx = transport or _default_vlm_transport
    pw, ph = im.size

    if target_classes is not None:
        cls_tuple = tuple(int(c) for c in target_classes if int(c) in (5, 6)) or (5, 6)
    else:
        cls_tuple = (5,) if m3_mode == "block_only" else (5, 6)

    if cls_tuple == (6,):
        eff_mode = "num_only"
        base_prompt = M3_NUM_ONLY_PROMPT
        usr_prompt = "请仅标出下图中每道外层大题的大题号框 num_boxes（只输出 JSON）："
    elif cls_tuple == (5,):
        eff_mode = "block_only"
        base_prompt = M3_BLOCK_ONLY_PROMPT
        usr_prompt = "请标出下图中每道大题的完整范围框 box（只输出 JSON）："
    else:
        eff_mode = "block_and_num"
        base_prompt = M3_BLOCK_NUM_PROMPT
        usr_prompt = "请标出下图中每道大题的完整范围框 box 及外层大题号 num_box（只输出 JSON）："

    anchor_note = _format_qno_anchors_note(qno_anchors, pw, ph) if (5 in cls_tuple and qno_anchors) else ""
    sys_prompt = base_prompt + (M3_GRID_NOTE if use_grid else "")
    usr_prompt = usr_prompt + anchor_note
    img_bytes = _render_grid_bytes(im) if use_grid else _raw_jpeg_bytes(im)
    resp = _call_transport(tx, eff_cfg, sys_prompt, usr_prompt, img_bytes, timeout=timeout, few_shot_examples=few_shot_examples)
    usage = resp.get("usage") or {}
    price = resolve_vlm_price(eff_cfg, root=root)
    cost = _compute_cost_cny(usage, price)
    yboxes = parse_vlm_prelabel_boxes("m3", resp.get("content") or "", pw, ph, m3_mode=eff_mode, target_classes=cls_tuple)

    q_nums: list[int | None] = []
    parsed_raw = _extract_json_obj(resp.get("content") or "")
    raw_arr = parsed_raw.get("blocks") if isinstance(parsed_raw, dict) else (parsed_raw if isinstance(parsed_raw, list) else [])
    if not raw_arr and isinstance(parsed_raw, dict):
        raw_arr = parsed_raw.get("items") or []
    for it in raw_arr or []:
        if not isinstance(it, dict):
            continue
        if _box_1000_to_yolo(it.get("box") or it.get("block"), 5, pw, ph):
            qs = "".join(ch for ch in str(it.get("q") or "").strip() if ch.isdigit())
            q_nums.append(int(qs) if qs else None)
    model_tag = f"vlm_api:{eff_cfg.get('model') or 'vlm'}"
    pboxes = yolo_to_pixel_boxes(
        yboxes, pw, ph,
        offset_x=offset_x, offset_y=offset_y,
        source="vlm_api", verified=False, model=model_tag,
    )
    q_idx = 0
    for pb in pboxes:
        if int(pb.get("cls", -1)) == 5:
            if q_idx < len(q_nums) and q_nums[q_idx] is not None:
                pb["q"] = q_nums[q_idx]
            q_idx += 1
    return {
        "ok": True,
        "task": "m3",
        "target_classes": list(cls_tuple),
        "few_shot_count": len(few_shot_examples or []),
        "yolo_boxes": yboxes,
        "pixel_boxes": pboxes,
        "usage": usage,
        "cost_cny": round(cost, 6),
        "ms": float(resp.get("ms") or 0.0),
        "model": model_tag,
        "raw_content": str(resp.get("content") or ""),
    }


def infer_m4_vlm_on_image(
    im: Image.Image,
    *,
    cfg: dict | None = None,
    root: Path = ROOT,
    target_classes: tuple[int, ...] | list[int] | None = None,
    use_grid: bool = False,
    few_shot_examples: list[dict] | None = None,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    transport: Callable | None = None,
    timeout: float = 90.0,
) -> dict:
    """对单张 M3 单题裁图调用 VLM API，按勾选类别返回 M4 (7:小题号 / 9:填空行) 伪标注框。"""
    eff_cfg = _resolve_cfg(cfg, root, transport)
    tx = transport or _default_vlm_transport
    pw, ph = im.size
    cls_tuple = tuple(int(c) for c in (target_classes or (7, 9)) if int(c) in (7, 9)) or (7, 9)
    cls_desc = "和".join({7: "sub_no（小题号）", 9: "blank（填空行）"}[c] for c in cls_tuple)
    sys_prompt = M4_PROMPT + (M3_GRID_NOTE if use_grid else "")
    usr_prompt = f"请标出图中的 {cls_desc}，仅返回 JSON："
    img_bytes = _render_grid_bytes(im) if use_grid else _raw_jpeg_bytes(im)
    resp = _call_transport(tx, eff_cfg, sys_prompt, usr_prompt, img_bytes, timeout=timeout, few_shot_examples=few_shot_examples)
    usage = resp.get("usage") or {}
    price = resolve_vlm_price(eff_cfg, root=root)
    cost = _compute_cost_cny(usage, price)
    yboxes = parse_vlm_prelabel_boxes("m4", resp.get("content") or "", pw, ph, target_classes=cls_tuple)
    model_tag = f"vlm_api:{eff_cfg.get('model') or 'vlm'}"
    pboxes = yolo_to_pixel_boxes(
        yboxes, pw, ph,
        offset_x=offset_x, offset_y=offset_y,
        source="vlm_api", verified=False, model=model_tag,
    )
    return {
        "ok": True,
        "task": "m4",
        "target_classes": list(cls_tuple),
        "few_shot_count": len(few_shot_examples or []),
        "yolo_boxes": yboxes,
        "pixel_boxes": pboxes,
        "usage": usage,
        "cost_cny": round(cost, 6),
        "ms": float(resp.get("ms") or 0.0),
        "model": model_tag,
        "raw_content": str(resp.get("content") or ""),
    }
