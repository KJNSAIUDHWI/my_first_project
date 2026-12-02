# -*- coding: utf-8 -*-
"""训练数据批量预标注与 M3->M4 自动裁图模块（单图 VLM 推理原语已拆至 training/vlm_box_infer.py）。

严格约束：
1. 绝不覆盖已审核（reviewed=True）或特殊标记（special=True）的图片。
2. VLM API 生成的框以 `"来源": "vlm_api"` 写入 `预标注` 事件，`reviewed` 保持 False；
   在 8900 中以「API伪标注（虚线框 + 橙金标识）」区分，只有人工审核提交后才转正进入训练快照。
3. 支持预算上限（max_cost_cny）、数量上限（limit）、断点续跑（默认跳过已有待审框）、与并发限流。
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

from PIL import Image

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.api_pricing import lookup_model_price  # noqa: E402
from engine.paths import ROOT, ensure_training_db_layout, resolve_training_db_dir  # noqa: E402
from engine.vlm_client import load_vlm_config  # noqa: E402
from training import box_log  # noqa: E402
from training.vlm_box_infer import (  # noqa: E402, F401
    M3_BLOCK_NUM_PROMPT,
    M3_BLOCK_ONLY_PROMPT,
    M3_GRID_NOTE,
    M4_PROMPT,
    _box_1000_to_yolo,
    _compute_cost_cny,
    _default_vlm_transport,
    _raw_jpeg_bytes,
    _render_grid_bytes,
    infer_m3_vlm_on_image,
    infer_m4_vlm_on_image,
    pad_thin_crop_bounds,
    parse_vlm_prelabel_boxes,
)


def default_engine_for_task(task: str) -> str:
    return "vlm_api" if task in ("m3", "m4") else "yolo"


def _read_state_at(root: Path, task: str, stem: str, data_root: Path | None = None) -> dict:
    eff_data = resolve_training_db_dir(override=data_root, root_dir=root)
    return box_log.load_state_at(eff_data, task, stem)


def _append_pred_at(root: Path, task: str, stem: str, ev_data: dict, data_root: Path | None = None) -> dict:
    eff_data = resolve_training_db_dir(override=data_root, root_dir=root)
    with box_log.LOCK:
        ev = box_log.append_event(task, stem, ev_data, data_root=eff_data)
        box_log.sync_progress(task, stem, data_root=eff_data)
        return ev


def prepare_m4_crops_from_m3(
    root: Path = ROOT,
    limit: int = 0,
    only_reviewed: bool = True,
    min_w: int = 40,
    min_h: int = 14,
    *,
    data_root: Path | None = None,
) -> dict:
    """从已有 data/m3/ 中的大题框 (cls=5) 裁出独立单题图片到 data/m4/images/（极薄单行自动向上补白）。"""
    eff_data = resolve_training_db_dir(override=data_root, root_dir=root)
    m3_img_dir = eff_data / "m3" / "images"
    m4_img_dir = eff_data / "m4" / "images"
    if not m3_img_dir.is_dir():
        return {"ok": False, "error": f"未找到 M3 图片目录：{m3_img_dir}", "created": 0, "skipped_existing": 0, "total_m4_images": 0}
    ensure_training_db_layout(eff_data, tasks=("m4",))

    created = 0
    skipped_existing = 0
    scanned_m3 = 0
    for img_path in sorted(m3_img_dir.glob("*.jpg")):
        stem = img_path.stem
        st = _read_state_at(root, "m3", stem, data_root=eff_data)
        if st.get("special"):
            continue
        if only_reviewed and not st.get("reviewed"):
            continue
        blks = [b for b in (st.get("boxes") or []) if int(b[0]) == 5]
        if not blks:
            continue
        scanned_m3 += 1
        blks.sort(key=lambda b: (float(b[2]), float(b[1])))
        with Image.open(img_path) as im:
            pw, ph = im.size
            for qidx, b in enumerate(blks, 1):
                _, cx, cy, bw, bh = map(float, b)
                raw_x1, raw_y1 = (cx - bw / 2.0) * pw, (cy - bh / 2.0) * ph
                raw_x2, raw_y2 = (cx + bw / 2.0) * pw, (cy + bh / 2.0) * ph
                if (raw_x2 - raw_x1) < min_w or (raw_y2 - raw_y1) < min_h:
                    continue
                x1, y1, x2, y2 = pad_thin_crop_bounds([raw_x1, raw_y1, raw_x2, raw_y2], pw, ph, min_h=38, pad_x=4, pad_bottom=4)
                if x2 - x1 < min_w or y2 - y1 < min_h:
                    continue
                m4_stem = f"{stem}.单题{qidx}"
                dst = m4_img_dir / f"{m4_stem}.jpg"
                if dst.is_file():
                    skipped_existing += 1
                    continue
                im.crop((x1, y1, x2, y2)).convert("RGB").save(dst, format="JPEG", quality=95)
                created += 1
                if limit > 0 and created >= limit:
                    total_m4 = len(list(m4_img_dir.glob("*.jpg")))
                    return {
                        "ok": True,
                        "scanned_m3": scanned_m3,
                        "created": created,
                        "skipped_existing": skipped_existing,
                        "total_m4_images": total_m4,
                        "message": f"已从 M3 大题框新切出 {created} 张 M4 单题图（已有 {skipped_existing} 张跳过，当前共 {total_m4} 张）",
                    }

    total_m4 = len(list(m4_img_dir.glob("*.jpg")))
    return {
        "ok": True,
        "scanned_m3": scanned_m3,
        "created": created,
        "skipped_existing": skipped_existing,
        "total_m4_images": total_m4,
        "message": f"已扫描 {scanned_m3} 张 M3 图，新切出 {created} 张 M4 单题图（当前共 {total_m4} 张）",
    }


def run_prelabel(
    task: str,
    *,
    root: Path = ROOT,
    data_root: Path | None = None,
    engine: str = "auto",
    scope: str = "unboxed",
    overwrite_pred: bool = False,
    limit: int = 0,
    max_cost_cny: float = 0.0,
    m3_mode: str = "block_only",
    use_grid: bool | None = None,
    concurrency: int = 4,
    stems: list[str] | None = None,
    transport: Callable | None = None,
    progress_cb: Callable[[dict], None] | None = None,
    cancel_event: threading.Event | None = None,
    vlm_profile: str | None = None,
    vlm_cfg: dict | None = None,
) -> dict:
    """对 data/<task>/images 中的未审图片运行 VLM API 或本地 YOLO 预标注，绝不覆盖已审或特殊样本。"""
    if task not in ("m1", "m2", "m3", "m4"):
        raise ValueError(f"不支持的预标注模块：{task}")
    eff_engine = default_engine_for_task(task) if engine == "auto" else engine
    if eff_engine not in ("vlm_api", "yolo"):
        raise ValueError(f"未知预标注引擎：{eff_engine}")
    if eff_engine == "vlm_api" and task not in ("m3", "m4"):
        raise ValueError("M1/M2 已具备高准确度本地 YOLO 权重，请用 --engine yolo 或默认自动模式")

    eff_data = resolve_training_db_dir(override=data_root, root_dir=root)
    img_dir = eff_data / task / "images"
    if not img_dir.is_dir():
        return {"ok": False, "error": f"未找到图片目录：{img_dir}"}

    all_stems = sorted(p.stem for p in img_dir.glob("*.jpg"))
    if stems is not None:
        wanted = set(stems)
        all_stems = [s for s in all_stems if s in wanted]

    targets: list[str] = []
    skipped_reviewed = 0
    skipped_existing_pred = 0
    for stem in all_stems:
        st = _read_state_at(root, task, stem, data_root=eff_data)
        if st.get("reviewed") or st.get("special"):
            skipped_reviewed += 1
            continue
        has_boxes = bool(st.get("boxes"))
        if scope in ("unboxed", "unreviewed") and has_boxes and not overwrite_pred:
            skipped_existing_pred += 1
            continue
        targets.append(stem)

    if limit > 0:
        targets = targets[:limit]

    total = len(targets)
    if total == 0:
        return {
            "ok": True,
            "task": task,
            "engine": eff_engine,
            "total": 0,
            "done": 0,
            "succeeded": 0,
            "failed": 0,
            "skipped_reviewed": skipped_reviewed,
            "skipped_existing_pred": skipped_existing_pred,
            "total_boxes": 0,
            "cost_cny": 0.0,
            "stopped_by": "",
            "message": f"{task.upper()} 当前没有待预标注图片（已审 {skipped_reviewed} 张、已有待审框 {skipped_existing_pred} 张均已保护跳过）",
        }

    ensure_training_db_layout(eff_data, tasks=(task,))

    eff_grid = (task == "m3") if use_grid is None else bool(use_grid)
    res_summary = {
        "ok": True,
        "task": task,
        "engine": eff_engine,
        "total": total,
        "done": 0,
        "succeeded": 0,
        "failed": 0,
        "skipped_reviewed": skipped_reviewed,
        "skipped_existing_pred": skipped_existing_pred,
        "total_boxes": 0,
        "cost_cny": 0.0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "stopped_by": "",
        "errors": [],
    }
    if progress_cb:
        progress_cb(dict(res_summary, status="running"))

    if eff_engine == "yolo":
        return _run_yolo_prelabel_loop(task, targets, img_dir, root, res_summary, progress_cb, cancel_event, data_root=eff_data)

    if transport is not None:
        cfg = {"provider": "mock", "model": "mock-vlm", "endpoint": "http://mock", "api_key": "mock"}
    elif isinstance(vlm_cfg, dict):
        cfg = dict(vlm_cfg)
    else:
        cfg = load_vlm_config(root, profile_id=vlm_profile)
    if transport is None and not cfg.get("api_key"):
        return {"ok": False, "error": "尚未配置视觉大模型 API Key，请先在工作台顶栏「API」填写并测试连通性"}

    price = lookup_model_price(cfg.get("model") or "", provider=cfg.get("provider") or "", root=root)
    if not price and cfg.get("provider") != "mock":
        price = {"input_per_m": 0.8, "output_per_m": 2.7, "cache_hit_per_m": 0.16}
    tx = transport or _default_vlm_transport

    if task == "m4":
        sys_prompt = M4_PROMPT + (M3_GRID_NOTE if eff_grid else "")
        usr_prompt = "请标出图中的 sub_no（小题号）和 blank（填空行），仅返回 JSON："
    else:
        base_m3 = M3_BLOCK_ONLY_PROMPT if m3_mode == "block_only" else M3_BLOCK_NUM_PROMPT
        sys_prompt = base_m3 + (M3_GRID_NOTE if eff_grid else "")
        usr_prompt = "请标出下图中每道大题的完整范围框 box（只输出 JSON）："

    state_lock = threading.Lock()
    stop_flag = threading.Event()
    workers = max(1, min(12, int(concurrency or 4)))

    def _one(stem: str) -> None:
        if stop_flag.is_set() or (cancel_event and cancel_event.is_set()):
            return
        img_path = img_dir / f"{stem}.jpg"
        try:
            with Image.open(img_path) as im:
                pw, ph = im.size
                img_bytes = _render_grid_bytes(im) if eff_grid else _raw_jpeg_bytes(im)
            resp = tx(cfg, sys_prompt, usr_prompt, img_bytes)
            usage = resp.get("usage") or {}
            cost = _compute_cost_cny(usage, price)
            yboxes = parse_vlm_prelabel_boxes(task, resp.get("content") or "", pw, ph, m3_mode=m3_mode)
            _append_pred_at(root, task, stem, {
                "e": "pred",
                "model": f"vlm_api:{cfg.get('model') or 'vlm'}",
                "source": "vlm_api",
                "cost_cny": cost,
                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "completion_tokens": int(usage.get("completion_tokens") or 0),
                "cached_tokens": int(((usage.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0),
                "boxes": yboxes,
            }, data_root=eff_data)
            with state_lock:
                res_summary["succeeded"] += 1
                res_summary["total_boxes"] += len(yboxes)
                res_summary["cost_cny"] = round(res_summary["cost_cny"] + cost, 6)
                res_summary["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
                res_summary["completion_tokens"] += int(usage.get("completion_tokens") or 0)
                res_summary["done"] += 1
                if max_cost_cny > 0 and res_summary["cost_cny"] >= max_cost_cny:
                    res_summary["stopped_by"] = "budget"
                    stop_flag.set()
                snap = dict(res_summary, status="running")
        except Exception as exc:
            with state_lock:
                res_summary["failed"] += 1
                res_summary["done"] += 1
                if len(res_summary["errors"]) < 20:
                    res_summary["errors"].append(f"{stem}: {exc}")
                snap = dict(res_summary, status="running")
        if progress_cb:
            progress_cb(snap)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_one, s) for s in targets]
        for fut in as_completed(futs):
            fut.result()
            if cancel_event and cancel_event.is_set() and not res_summary["stopped_by"]:
                res_summary["stopped_by"] = "cancelled"
                stop_flag.set()

    stop_note = ""
    if res_summary["stopped_by"] == "budget":
        stop_note = f"（已触达预算上限 ¥{max_cost_cny:.2f} 自动停止）"
    elif res_summary["stopped_by"] == "cancelled":
        stop_note = "（已按指令手动中止，未处理图片可随时续跑）"
    res_summary["message"] = (
        f"{task.upper()} API 伪标注完成：成功 {res_summary['succeeded']}/{total} 张，"
        f"生成 {res_summary['total_boxes']} 个待审伪标注框，花费约 ¥{res_summary['cost_cny']:.4f}{stop_note}"
    )
    return res_summary


def _run_yolo_prelabel_loop(
    task: str,
    targets: list[str],
    img_dir: Path,
    root: Path,
    res_summary: dict,
    progress_cb: Callable[[dict], None] | None,
    cancel_event: threading.Event | None,
    *,
    data_root: Path | None = None,
) -> dict:
    total = len(targets)
    skipped_reviewed = res_summary["skipped_reviewed"]
    eff_data = resolve_training_db_dir(override=data_root, root_dir=root)
    if task == "m4":
        from ultralytics import YOLO  # noqa: E402
        from engine.model_registry import current as current_weight  # noqa: E402
        w_path = current_weight("m4")
        yolo_m4 = YOLO(str(w_path))
        cls_map = {0: 7, 1: 9}
        for stem in targets:
            if cancel_event and cancel_event.is_set():
                res_summary["stopped_by"] = "cancelled"
                break
            try:
                with Image.open(img_dir / f"{stem}.jpg") as im:
                    pw, ph = im.size
                    preds = yolo_m4.predict(source=im, imgsz=1024, conf=0.25, verbose=False)
                yboxes = []
                if preds and getattr(preds[0], "boxes", None) is not None:
                    for (bx1, by1, bx2, by2), rc in zip(preds[0].boxes.xyxy.tolist(), preds[0].boxes.cls.tolist()):
                        cid = cls_map.get(int(rc))
                        if cid is None:
                            continue
                        bw, bh = round(max(0.0, bx2 - bx1) / pw, 6), round(max(0.0, by2 - by1) / ph, 6)
                        if bw > 1e-4 and bh > 1e-4:
                            yboxes.append([cid, round((bx1 + bx2) / (2.0 * pw), 6), round((by1 + by2) / (2.0 * ph), 6), bw, bh])
                _append_pred_at(root, task, stem, {
                    "e": "pred", "model": f"yolo:{w_path.name}", "model_path": str(w_path),
                    "source": "yolo", "boxes": yboxes,
                }, data_root=eff_data)
                res_summary["succeeded"] += 1
                res_summary["total_boxes"] += len(yboxes)
            except Exception as exc:
                res_summary["failed"] += 1
                if len(res_summary["errors"]) < 20:
                    res_summary["errors"].append(f"{stem}: {exc}")
            res_summary["done"] += 1
            if progress_cb:
                progress_cb(dict(res_summary, status="running"))
    else:
        from engine.recognizer_core import Recognizer  # noqa: E402
        rec = Recognizer(device="auto")
        for stem in targets:
            if cancel_event and cancel_event.is_set():
                res_summary["stopped_by"] = "cancelled"
                break
            try:
                with Image.open(img_dir / f"{stem}.jpg") as im:
                    pw, ph = im.size
                    dets = rec.infer(task, im)
                yboxes = []
                for d in dets:
                    bx1, by1, bx2, by2 = map(float, d["box"])
                    bw, bh = round(max(0.0, bx2 - bx1) / pw, 6), round(max(0.0, by2 - by1) / ph, 6)
                    if bw > 1e-4 and bh > 1e-4:
                        yboxes.append([int(d["cls"]), round((bx1 + bx2) / (2.0 * pw), 6), round((by1 + by2) / (2.0 * ph), 6), bw, bh])
                _append_pred_at(root, task, stem, {"e": "pred", "model": f"yolo:{task}", "source": "yolo", "boxes": yboxes}, data_root=eff_data)
                res_summary["succeeded"] += 1
                res_summary["total_boxes"] += len(yboxes)
            except Exception as exc:
                res_summary["failed"] += 1
                if len(res_summary["errors"]) < 20:
                    res_summary["errors"].append(f"{stem}: {exc}")
            res_summary["done"] += 1
            if progress_cb:
                progress_cb(dict(res_summary, status="running"))
    res_summary["message"] = (
        f"{task.upper()} 本地 YOLO 预标注完成：成功 {res_summary['succeeded']}/{total} 张，"
        f"共生成 {res_summary['total_boxes']} 个待审框（已保护跳过 {skipped_reviewed} 张已审）"
    )
    return res_summary


def main():
    ap = argparse.ArgumentParser(description="训练数据预标注与 M3->M4 裁图蒸馏命令行工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_crop = sub.add_parser("prepare-m4", help="从已审 data/m3 大题框 (cls=5) 切出 M4 单题图")
    p_crop.add_argument("--limit", type=int, default=0, help="最多新切多少张（0=全部）")
    p_crop.add_argument("--include-unreviewed", action="store_true", help="也从 M3 待审大图切图（默认只用已审）")

    p_pre = sub.add_parser("prelabel", help="运行 API 伪标注（M3/M4）或本地 YOLO 预标注（M1/M2）")
    p_pre.add_argument("--task", required=True, choices=("m1", "m2", "m3", "m4"))
    p_pre.add_argument("--engine", default="auto", choices=("auto", "vlm_api", "yolo"))
    p_pre.add_argument("--scope", default="unboxed", choices=("unboxed", "unreviewed"))
    p_pre.add_argument("--overwrite", action="store_true", help="重跑尚未审核的旧预标注框（仍绝不覆盖已审与特殊图）")
    p_pre.add_argument("--limit", type=int, default=0, help="本次最多处理多少张（0=全部）")
    p_pre.add_argument("--max-cost", type=float, default=0.0, help="本次最多花费多少元（CNY，0=不限）")
    p_pre.add_argument("--m3-mode", default="block_only", choices=("block_only", "block_and_num"))
    p_pre.add_argument("--grid", dest="use_grid", action="store_true", default=None)
    p_pre.add_argument("--no-grid", dest="use_grid", action="store_false")
    p_pre.add_argument("--concurrency", type=int, default=4)

    args = ap.parse_args()
    if args.cmd == "prepare-m4":
        res = prepare_m4_crops_from_m3(limit=args.limit, only_reviewed=not args.include_unreviewed)
    else:
        res = run_prelabel(
            args.task,
            engine=args.engine,
            scope=args.scope,
            overwrite_pred=args.overwrite,
            limit=args.limit,
            max_cost_cny=args.max_cost,
            m3_mode=args.m3_mode,
            use_grid=args.use_grid,
            concurrency=args.concurrency,
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    raise SystemExit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
