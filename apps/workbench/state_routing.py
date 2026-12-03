# -*- coding: utf-8 -*-
"""工作台 Step 3 状态树路由规划、参考图管理、单图零污染探测、AI 演播与增量 API 蒸馏 Mixin（CLI/GUI 同构）。"""
from __future__ import annotations

import base64
import copy
import inspect
import io
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw, ImageFont

from apps.workbench import core
from engine import app_config, layout_cluster
from engine.vlm_client import save_json, tolerant_json
from training import ref_examples
from training.vlm_box_infer import (
    _compute_cost_cny,
    _default_vlm_transport,
    _stream_vlm_transport,
    infer_m1_vlm_on_image,
    infer_m2_vlm_on_image,
    infer_m3_vlm_on_image,
    infer_m4_vlm_on_image,
    pad_thin_crop_bounds,
    resolve_vlm_price,
)

AUTO_PLAN_SYSTEM_PROMPT = """你是试卷 M3 蒸馏配置专家。请根据代表页画面和整批本地统计，直接输出精简的蒸馏配置 JSON（不要任何解释长文）。
画面图例：
- **蓝色/红色粗框 + 标签（z1 / 非选区 1, z2 / 非选区 2, ...）**：M1 切出的非选答题区；
- **绿色细框**：当前免费本地 M3 YOLO 切出的「大题框 (cls=5)」；
- **红色细框**：当前本地 M3 YOLO 切出的「大题号 (cls=6)」。

判定规则：
1. 聚焦检查每个非选区（z1, z2, ...）的本地 **M3 YOLO** 是否达标：
   - 整批大题框基本完整且绿框包住所有大题（无漏切、无多题合并、无截断实验/电路图）→ 保留本地 YOLO（`m3_engine: "yolo"`，省钱）。
   - 出现明显漏切大题框、0 框、错切、重叠碎框或截断附图 → 切换 API 蒸馏（`m3_engine: "vlm_api"`）。
2. 类别选择（`m3_classes`）：
   - 若该区本地大题号(6)在整批高度稳定准确，仅大题框(5)漏切/错切 → 必须返回 `[5]`（仅补大题框，保留高精度本地大题号）；
   - 仅当大题号(6)本身也漏检或错检时才返回 `[5, 6]`。
3. **重要防误报规则**：
   - 试卷中的「作图题」在 M1 阶段刻意不画框，**绝不要因此误选其他区**；
   - 默认不要自动开启 M4（`m4_engine: "skip"`），应先人工审核确认 M3 大题框后再按需做 M4。

只返回合法 JSON：
{"slots":[{"slot_id":"z1","m3_engine":"yolo","m3_classes":[5],"m4_engine":"skip","confidence":0.95,"reason":"12字以内短原因"}]}"""


def _load_font(size: int = 18):
    for fp in (r"C:\Windows\Fonts\msyhbd.ttc", r"C:\Windows\Fonts\msyh.ttc"):
        if Path(fp).is_file():
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _render_auto_plan_overlay(img_path: Path, page: dict, slots: list[dict]) -> bytes:
    """将代表页的 M1 非选区（蓝/红框）与本地 M3 框（绿框）绘制为紧凑预览图供 VLM 质检。"""
    with Image.open(img_path) as raw_im:
        im = raw_im.convert("RGB")
        orig_w, orig_h = im.size
        max_side = 1280
        scale = min(1.0, max_side / max(1, max(orig_w, orig_h)))
        if scale < 1.0:
            im = im.resize((max(1, int(orig_w * scale)), max(1, int(orig_h * scale))), Image.Resampling.BILINEAR)
        draw = ImageDraw.Draw(im)
        font = _load_font(max(14, int(20 * scale)))

        for b in page.get("boxes") or []:
            cid = int(b.get("cls", -1))
            if cid == 5 and len(b.get("box") or []) == 4:
                x1, y1, x2, y2 = [v * scale for v in b["box"]]
                draw.rectangle([x1, y1, x2, y2], outline=(22, 163, 74), width=3)
            elif cid == 6 and len(b.get("box") or []) == 4:
                x1, y1, x2, y2 = [v * scale for v in b["box"]]
                draw.rectangle([x1, y1, x2, y2], outline=(239, 68, 68), width=2)

        fills = [b for b in (page.get("boxes") or []) if int(b.get("cls", -1)) == 4 and len(b.get("box") or []) == 4]
        matched = layout_cluster.match_page_slots(fills, orig_w, orig_h, slots)
        for s in slots:
            sid = s["slot_id"]
            box = (matched.get(sid) or {}).get("box") or s.get("medoid_box")
            if not box or len(box) != 4:
                continue
            is_def = (s.get("health") or {}).get("status") == "defect"
            col = (239, 68, 68) if is_def else (37, 99, 235)
            x1, y1, x2, y2 = [v * scale for v in box]
            draw.rectangle([x1, y1, x2, y2], outline=col, width=4)
            disp = s.get("display_name") or s.get("label") or sid
            tag = f"{sid} ({disp})"
            tb = draw.textbbox((0, 0), tag, font=font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            draw.rectangle([x1, max(0, y1 - th - 6), x1 + tw + 10, max(th + 6, y1)], fill=col)
            draw.text((x1 + 5, max(2, y1 - th - 4)), tag, fill=(255, 255, 255), font=font)

        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=85)
        return buf.getvalue()


def _box_center_in(box: list[float], region: list[float], pad: float = 0.0) -> bool:
    cx = (float(box[0]) + float(box[2])) * 0.5
    cy = (float(box[1]) + float(box[3])) * 0.5
    return (
        float(region[0]) - pad <= cx <= float(region[2]) + pad
        and float(region[1]) - pad <= cy <= float(region[3]) + pad
    )


def _prepare_few_shot_cache(
    distill_cfg: dict[str, Any],
    *,
    root: Path,
    max_refs: int = 1,
) -> dict[str, list[dict]]:
    """为同一版面的批量/单图调用一次性构建确定性 Few-Shot 参考图前缀缓存（命中服务端 Prefix Cache）。"""
    if str(distill_cfg.get("input_mode") or "with_ref") != "with_ref":
        return {}
    tree = distill_cfg.get("tree") or {}
    ref_images = distill_cfg.get("ref_images") or {}
    use_grid = bool(distill_cfg.get("use_grid", True))
    cache: dict[str, list[dict]] = {}
    for stage in ("m1", "m2", "m3", "m4"):
        node = tree.get(stage) or {}
        if node.get("engine") != "vlm_api":
            continue
        cls_list = node.get("classes") or list(layout_cluster.STAGE_CLASSES[stage])
        eff_grid = False if stage == "m4" else use_grid
        examples = ref_examples.resolve_few_shot_examples(
            stage,
            ref_images.get(stage) or ["auto"],
            target_classes=cls_list,
            use_grid=eff_grid,
            max_refs=max_refs,
            root=root,
        )
        if examples:
            cache[stage] = examples
    return cache


def _run_distill_on_page(
    pg: dict,
    img_path: Path,
    cl: dict,
    distill_cfg: dict[str, Any],
    *,
    cfg: dict,
    root: Path,
    few_shot_cache: dict[str, list[dict]] | None = None,
    transport: Callable | None = None,
    stop_flag: threading.Event | None = None,
    cancel_event: threading.Event | None = None,
    m3_mode_override: str | None = None,
) -> dict[str, Any]:
    """在内存副本上对单页执行全四级（M1/M2/M3/M4）细粒度原位蒸馏替换，不直接修改磁盘。

    同时被单图探测（probe）与批量执行（execute）复用，保证探测与放量行为 100% 一致。
    """
    pid = str(pg.get("id") or "")
    tree = (distill_cfg or {}).get("tree") or {}
    use_grid = bool((distill_cfg or {}).get("use_grid", True))
    use_qno_anchor = bool((distill_cfg or {}).get("use_yolo_qno_anchor", True))
    fs_cache = few_shot_cache or {}

    boxes = copy.deepcopy(list(pg.get("boxes") or []))
    items = copy.deepcopy(list(pg.get("items") or []))
    items_changed = False
    added_api_boxes: list[dict] = []
    cleared_zone_rects: list[list[float]] = []

    used_item_ids = {str(it.get("id") or "") for it in items if isinstance(it, dict)}
    item_seq = len(items)

    def _alloc_api_item_id() -> str:
        nonlocal item_seq
        while True:
            cand = f"{pid}_v{item_seq:03d}"
            item_seq += 1
            if cand not in used_item_ids:
                used_item_ids.add(cand)
                return cand

    def _stopped() -> bool:
        return bool((stop_flag and stop_flag.is_set()) or (cancel_event and cancel_event.is_set()))

    page_cost = 0.0
    page_ms = 0.0
    counts = {"m1": 0, "m2": 0, "m3": 0, "m4": 0}
    calls_made = {"m1": 0, "m2": 0, "m3": 0, "m4": 0}

    with Image.open(img_path) as raw_im:
        im_rgb = raw_im.convert("RGB")
        pw, ph = im_rgb.size

        # 1) M1 整页版面细粒度替换
        m1_node = tree.get("m1") or {}
        if m1_node.get("engine") == "vlm_api" and not _stopped():
            m1_classes = [int(c) for c in (m1_node.get("classes") or [0, 1, 4]) if int(c) in (0, 1, 4)] or [0, 1, 4]
            m1_res = infer_m1_vlm_on_image(
                im_rgb,
                cfg=cfg,
                root=root,
                target_classes=m1_classes,
                use_grid=use_grid,
                few_shot_examples=fs_cache.get("m1"),
                transport=transport,
            )
            page_cost += float(m1_res.get("cost_cny") or 0.0)
            page_ms += float(m1_res.get("ms") or 0.0)
            calls_made["m1"] += 1
            new_m1 = m1_res.get("pixel_boxes") or []
            cls_set = set(m1_classes)
            boxes = [b for b in boxes if int(b.get("cls", -1)) not in cls_set]
            boxes.extend(new_m1)
            added_api_boxes.extend(copy.deepcopy(new_m1))
            counts["m1"] += len(new_m1)

        # 2) M2 选择区细粒度替换（只替换勾选的 2:题号 / 3:选项）
        m2_node = tree.get("m2") or {}
        if m2_node.get("engine") == "vlm_api" and not _stopped():
            m2_classes = [int(c) for c in (m2_node.get("classes") or [2, 3]) if int(c) in (2, 3)] or [2, 3]
            m2_target_ids = set(layout_cluster.resolve_stage_target_slots(cl, "m2"))
            c_slots = cl.get("choice_slots") or []
            p_choices = [b for b in boxes if int(b.get("cls", -1)) == 1 and len(b.get("box") or []) == 4]
            c_matched = layout_cluster.match_page_slots(p_choices, pw, ph, c_slots) if c_slots else {}
            target_zones: list[tuple[str, list[float]]] = []
            for s in c_slots:
                sid = s["slot_id"]
                if sid in m2_target_ids and sid in c_matched:
                    target_zones.append((sid, [float(v) for v in c_matched[sid]["box"]]))
            # 若刚用 M1 重切且尚无 choice_slots 匹配，兜底作用于当前页所有 cls=1
            if not target_zones and p_choices and not c_slots:
                target_zones = [(f"c_z{i}", [float(v) for v in b["box"]]) for i, b in enumerate(p_choices, 1)]

            cls_set = set(m2_classes)
            for sid, zbox in target_zones:
                if _stopped():
                    break
                ix1, iy1 = max(0, int(round(zbox[0]))), max(0, int(round(zbox[1])))
                ix2, iy2 = min(pw, int(round(zbox[2]))), min(ph, int(round(zbox[3])))
                if ix2 - ix1 < 24 or iy2 - iy1 < 24:
                    continue
                z_rect = [float(ix1), float(iy1), float(ix2), float(iy2)]
                c_crop = im_rgb.crop((ix1, iy1, ix2, iy2))
                m2_res = infer_m2_vlm_on_image(
                    c_crop,
                    cfg=cfg,
                    root=root,
                    target_classes=m2_classes,
                    use_grid=use_grid,
                    few_shot_examples=fs_cache.get("m2"),
                    offset_x=float(ix1),
                    offset_y=float(iy1),
                    transport=transport,
                )
                page_cost += float(m2_res.get("cost_cny") or 0.0)
                page_ms += float(m2_res.get("ms") or 0.0)
                calls_made["m2"] += 1
                new_m2 = m2_res.get("pixel_boxes") or []
                for nb in new_m2:
                    nb["slot_id"] = sid
                boxes = [
                    b for b in boxes
                    if not (int(b.get("cls", -1)) in cls_set and _box_center_in(b["box"], z_rect, pad=6.0))
                ]
                boxes.extend(new_m2)
                added_api_boxes.extend(copy.deepcopy(new_m2))
                counts["m2"] += len(new_m2)

        # 3) M3 非选区细粒度替换（只替换勾选的 5:大题框 / 6:大题号） + 4) M4 细框
        m3_node = tree.get("m3") or {}
        m4_node = tree.get("m4") or {}
        f_slots = cl.get("slots") or []

        m3_target_ids = set(layout_cluster.resolve_stage_target_slots(cl, "m3")) if m3_node.get("engine") == "vlm_api" else set()
        for s in f_slots:
            if s.get("m3_engine") == "vlm_api":
                m3_target_ids.add(s["slot_id"])

        m4_target_ids: set[str] = set()
        if m4_node.get("engine") == "vlm_api":
            m4_target_ids = set(m3_target_ids) if m3_target_ids else {s["slot_id"] for s in f_slots}
        for s in f_slots:
            if s.get("m4_engine") == "vlm_api":
                m4_target_ids.add(s["slot_id"])

        active_fill_ids = m3_target_ids | m4_target_ids
        if active_fill_ids and not _stopped():
            p_fills = [b for b in boxes if int(b.get("cls", -1)) == 4 and len(b.get("box") or []) == 4]
            f_matched = layout_cluster.match_page_slots(p_fills, pw, ph, f_slots) if f_slots else {}

            if m3_mode_override == "block_only":
                m3_classes = [5]
            elif m3_node.get("classes"):
                m3_classes = [int(c) for c in m3_node["classes"] if int(c) in (5, 6)] or [5, 6]
            else:
                m3_classes = [5] if m3_mode_override == "block_only" else [5, 6]
            m4_classes = [int(c) for c in (m4_node.get("classes") or [7, 9]) if int(c) in (7, 9)] or [7, 9]

            for s in f_slots:
                if _stopped():
                    break
                sid = s["slot_id"]
                if sid not in active_fill_ids:
                    continue
                fbox_dict = f_matched.get(sid)
                if not fbox_dict:
                    continue
                fx1, fy1, fx2, fy2 = [float(v) for v in fbox_dict["box"]]
                ix1, iy1 = max(0, int(round(fx1))), max(0, int(round(fy1)))
                ix2, iy2 = min(pw, int(round(fx2))), min(ph, int(round(fy2)))
                if ix2 - ix1 < 24 or iy2 - iy1 < 24:
                    continue
                zone_rect = [float(ix1), float(iy1), float(ix2), float(iy2)]

                # 3a) M3 替换
                if sid in m3_target_ids:
                    z_crop = im_rgb.crop((ix1, iy1, ix2, iy2))
                    qno_anchors = None
                    if m3_classes == [5] and use_qno_anchor:
                        # 提取本区已有本地大题号(6) 局部坐标作为锚点提示
                        qno_anchors = [
                            [
                                float(b["box"][0]) - ix1,
                                float(b["box"][1]) - iy1,
                                float(b["box"][2]) - ix1,
                                float(b["box"][3]) - iy1,
                            ]
                            for b in boxes
                            if int(b.get("cls", -1)) == 6 and _box_center_in(b["box"], zone_rect, pad=8.0)
                        ]
                    m3_res = infer_m3_vlm_on_image(
                        z_crop,
                        cfg=cfg,
                        root=root,
                        m3_mode="block_only" if m3_classes == [5] else "block_and_num",
                        target_classes=m3_classes,
                        qno_anchors=qno_anchors,
                        use_grid=use_grid,
                        few_shot_examples=fs_cache.get("m3"),
                        offset_x=float(ix1),
                        offset_y=float(iy1),
                        transport=transport,
                    )
                    page_cost += float(m3_res.get("cost_cny") or 0.0)
                    page_ms += float(m3_res.get("ms") or 0.0)
                    calls_made["m3"] += 1
                    new_m3 = m3_res.get("pixel_boxes") or []
                    for nb in new_m3:
                        nb["slot_id"] = sid

                    cls_set = set(m3_classes)
                    # 细粒度原位替换：仅移除本区被勾选的 M3 类别，保留未勾选的类别（如保留原高精度大题号 cls=6！）
                    boxes = [
                        b for b in boxes
                        if not (int(b.get("cls", -1)) in cls_set and _box_center_in(b["box"], zone_rect, pad=8.0))
                    ]
                    boxes.extend(new_m3)
                    added_api_boxes.extend(copy.deepcopy(new_m3))
                    counts["m3"] += len(new_m3)

                    if 5 in cls_set:
                        cleared_zone_rects.append(zone_rect)
                        items = [
                            it for it in items
                            if not (
                                it.get("kind") == "fill"
                                and isinstance(it.get("box"), list)
                                and len(it["box"]) == 4
                                and _box_center_in(it["box"], zone_rect, pad=8.0)
                            )
                        ]
                        for nb in new_m3:
                            if int(nb.get("cls", -1)) == 5:
                                ident = _alloc_api_item_id()
                                nb["item_id"] = ident
                                q_val = nb.get("q")
                                items.append({
                                    "id": ident,
                                    "page_id": pid,
                                    "kind": "fill",
                                    "box": list(nb["box"]),
                                    "number": int(q_val) if isinstance(q_val, int) else None,
                                    "source_box": "vlm_api",
                                    "issues": [],
                                    "status": "待可选识字",
                                })
                        items_changed = True

                # 3b) M4 细框替换（基于当前该区最新 cls=5 单题框）
                if sid in m4_target_ids:
                    cur_q_blocks = [
                        b for b in boxes
                        if int(b.get("cls", -1)) == 5 and _box_center_in(b["box"], zone_rect, pad=8.0)
                    ]
                    cur_q_blocks.sort(key=lambda b: (round(float(b["box"][1]), 1), round(float(b["box"][0]), 1)))
                    cls4_set = set(m4_classes)
                    boxes = [
                        b for b in boxes
                        if not (int(b.get("cls", -1)) in cls4_set and _box_center_in(b["box"], zone_rect, pad=8.0))
                    ]
                    for qb in cur_q_blocks:
                        if _stopped():
                            break
                        qx1, qy1, qx2, qy2 = pad_thin_crop_bounds(
                            qb["box"], pw, ph, min_h=38, pad_x=4, pad_bottom=4,
                            bounds=(ix1, iy1, ix2, iy2),
                        )
                        if qx2 - qx1 < 36 or qy2 - qy1 < 14:
                            continue
                        q_crop = im_rgb.crop((qx1, qy1, qx2, qy2))
                        m4_res = infer_m4_vlm_on_image(
                            q_crop,
                            cfg=cfg,
                            root=root,
                            target_classes=m4_classes,
                            use_grid=False,
                            few_shot_examples=fs_cache.get("m4"),
                            offset_x=float(qx1),
                            offset_y=float(qy1),
                            transport=transport,
                        )
                        page_cost += float(m4_res.get("cost_cny") or 0.0)
                        page_ms += float(m4_res.get("ms") or 0.0)
                        calls_made["m4"] += 1
                        new_m4 = m4_res.get("pixel_boxes") or []
                        for nb in new_m4:
                            nb["slot_id"] = sid
                        boxes.extend(new_m4)
                        added_api_boxes.extend(copy.deepcopy(new_m4))
                        counts["m4"] += len(new_m4)

    return {
        "boxes": boxes,
        "items": items,
        "items_changed": items_changed,
        "api_boxes": added_api_boxes,
        "cleared_zone_rects": cleared_zone_rects,
        "counts": counts,
        "calls_made": calls_made,
        "cost_cny": round(page_cost, 6),
        "ms": round(page_ms, 1),
    }


class WorkbenchRoutingMixin:
    def _resolve_routing_batch(self, batch_id: str | None = None) -> tuple[dict, Path]:
        active = core.set_active_batch(batch_id, self.batches_root) if batch_id else core.get_active_batch(self.batches_root)
        if not active:
            raise ValueError("当前没有已导入的批次")
        rec_dir = Path(active["recognize_dir"])
        if not (rec_dir / "results.json").is_file():
            raise ValueError("当前批次尚未完成本地检测（缺少 results.json）")
        return active, rec_dir

    def routing_job_snapshot(self) -> dict:
        with self._lock:
            return {
                **self.routing_job,
                "logs": list(self.routing_job.get("logs") or [])[-80:],
                "errors": list(self.routing_job.get("errors") or [])[-20:],
            }

    def _load_or_init_plan(self, active: dict, rec_dir: Path, auto_cluster: bool = True) -> dict | None:
        plan_path = rec_dir / "routing_plan.json"
        plan = None
        if plan_path.is_file():
            try:
                loaded = json.loads(plan_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and loaded.get("batch_id") == active["batch_id"]:
                    plan = layout_cluster.ensure_plan_v2(loaded, rec_dir, root=self.root)
            except Exception:
                pass
        if plan is None:
            if not auto_cluster:
                return None
            plan = layout_cluster.build_initial_routing_plan(active["batch_id"], rec_dir, root=self.root)
        if isinstance(plan, dict):
            sw = plan.setdefault("switches", {"api_prelabel_enabled": False, "ocr_handwriting_enabled": False})
            if "filter_unmatched_m3" not in sw:
                res_meta = core.read_json(rec_dir / "results.json", {}) or {}
                sw["filter_unmatched_m3"] = bool(
                    (res_meta.get("settings") or {}).get("filter_unmatched_m3")
                    or core.get_infer_settings(self.batches_root).get("filter_unmatched_m3", False)
                )
                filt_cnt = sum(len(p.get("_filtered_unmatched_boxes") or []) for p in (res_meta.get("pages") or []))
                plan["filter_stats"] = {"filtered_boxes": filt_cnt}
        return plan

    def _find_cluster_for_page(self, plan: dict | None, page_id: str) -> dict | None:
        if not isinstance(plan, dict):
            return None
        for c in plan.get("clusters") or []:
            if page_id in (c.get("page_ids") or []):
                return c
        return None

    def _build_page_preview_payload(
        self,
        rec_dir: Path,
        batch_id: str,
        page_id: str,
        *,
        plan: dict | None = None,
    ) -> dict | None:
        results = core.read_json(rec_dir / "results.json", {}) or {}
        pages = results.get("pages") or []
        pg = next((p for p in pages if p.get("id") == page_id), None)
        if pg is None and pages:
            pg = pages[0]
        if pg is None:
            return None
        pid = str(pg.get("id") or "")
        cl = self._find_cluster_for_page(plan, pid)
        health = layout_cluster.evaluate_page_health(
            pg,
            cl.get("choice_slots") if cl else None,
            cl.get("slots") if cl else None,
        )
        return {
            "page_id": pid,
            "name": pg.get("name") or "",
            "width": int(pg.get("width") or 0),
            "height": int(pg.get("height") or 0),
            "status": pg.get("status") or "",
            "image_url": f"/api/routing/page-image?batch_id={batch_id}&page_id={pid}",
            "boxes": pg.get("boxes") or [],
            "items_count": len(pg.get("items") or []),
            "transcribed_count": sum(1 for it in (pg.get("items") or []) if "transcription" in it),
            "health": health,
        }

    def routing_get_plan(self, batch_id: str | None = None, auto_cluster: bool = True) -> dict:
        try:
            active, rec_dir = self._resolve_routing_batch(batch_id)
        except Exception as exc:
            return {"ok": False, "error": str(exc), "plan": None, "routing_job": self.routing_job_snapshot()}
        plan = self._load_or_init_plan(active, rec_dir, auto_cluster=auto_cluster)
        distill_defaults = app_config.get_distill_config(root=self.root)
        if not plan:
            return {
                "ok": True,
                "batch_id": active["batch_id"],
                "plan": None,
                "page": None,
                "distill_defaults": distill_defaults,
                "routing_job": self.routing_job_snapshot(),
            }
        av = plan.get("active_view") or {}
        page_payload = self._build_page_preview_payload(rec_dir, active["batch_id"], str(av.get("page_id") or ""), plan=plan)
        return {
            "ok": True,
            "batch_id": active["batch_id"],
            "plan": plan,
            "page": page_payload,
            "distill_defaults": distill_defaults,
            "routing_job": self.routing_job_snapshot(),
        }

    def routing_cluster(self, batch_id: str | None = None, preserve_existing: bool = True, source: str = "gui") -> dict:
        active, rec_dir = self._resolve_routing_batch(batch_id)
        plan = layout_cluster.build_initial_routing_plan(
            active["batch_id"], rec_dir, root=self.root, preserve_existing=preserve_existing,
        )
        msg = f"版面分组与 1:1 配对体检完成：{len(plan.get('clusters') or [])} 个版面（有效 {plan['valid_pages']}/{plan['total_pages']} 页）"
        self.bus.publish({
            "source": source,
            "step": "routing_plan",
            "action": "cluster",
            "status": "ready",
            "batch_id": active["batch_id"],
            "plan": plan,
            "message": msg,
        })
        av = plan.get("active_view") or {}
        return {
            "ok": True,
            "batch_id": active["batch_id"],
            "plan": plan,
            "page": self._build_page_preview_payload(rec_dir, active["batch_id"], str(av.get("page_id") or ""), plan=plan),
            "distill_defaults": app_config.get_distill_config(root=self.root),
            "message": msg,
        }

    def _apply_unmatched_m3_filter_batch(self, active: dict, rec_dir: Path, enabled: bool) -> dict:
        """对当前批次 results.json 与 pages/*.json 执行可逆无题号 M3 框过滤/还原。"""
        from engine.recognizer_core import apply_unmatched_m3_filter_page

        results_path = rec_dir / "results.json"
        results = json.loads(results_path.read_text(encoding="utf-8"))
        pages = results.get("pages") or []
        total_filtered = 0
        total_restored = 0
        affected_pages = 0

        for pg in pages:
            if pg.get("error"):
                continue
            r = apply_unmatched_m3_filter_page(pg, enabled)
            total_filtered += int(r.get("filtered_boxes") or 0)
            total_restored += int(r.get("restored_boxes") or 0)
            if r.get("changed"):
                affected_pages += 1
                pid = str(pg.get("id") or "")
                pfile = rec_dir / "pages" / f"{pid}.json"
                if pfile.is_file():
                    try:
                        pf = json.loads(pfile.read_text(encoding="utf-8"))
                        pf["boxes"] = pg.get("boxes") or []
                        pf["items"] = pg.get("items") or []
                        pf["_filtered_unmatched_boxes"] = pg.get("_filtered_unmatched_boxes") or []
                        pf["_filtered_unmatched_items"] = pg.get("_filtered_unmatched_items") or []
                        if isinstance(pf.get("stage_counts"), dict):
                            pf["stage_counts"]["m3_unmatched_filtered"] = len(pf["_filtered_unmatched_boxes"])
                        save_json(pfile, pf)
                    except Exception:
                        pass

        settings = results.get("settings")
        if not isinstance(settings, dict):
            settings = {}
            results["settings"] = settings
        settings["filter_unmatched_m3"] = bool(enabled)

        stats = results.get("stats")
        if isinstance(stats, dict):
            all_items = [it for p in pages for it in (p.get("items") or [])]
            stats["fill_items"] = sum(1 for it in all_items if it.get("kind") == "fill")
            stats["m3_boxes"] = sum(
                1 for p in pages for b in (p.get("boxes") or [])
                if int(b.get("cls", -1)) in (5, 6)
            )
            stats["m3_unmatched_filtered"] = total_filtered
        save_json(results_path, results)
        return {
            "enabled": bool(enabled),
            "filtered_boxes": total_filtered,
            "restored_boxes": total_restored,
            "affected_pages": affected_pages,
        }

    def routing_set_switches(self, body: dict, source: str = "gui") -> dict:
        active, rec_dir = self._resolve_routing_batch(body.get("batch_id"))
        plan = self._load_or_init_plan(active, rec_dir, auto_cluster=True)
        assert plan is not None
        sw = plan.setdefault("switches", {"api_prelabel_enabled": False, "ocr_handwriting_enabled": False, "filter_unmatched_m3": False})
        if "api_prelabel_enabled" in body:
            sw["api_prelabel_enabled"] = bool(body["api_prelabel_enabled"])
        if "ocr_handwriting_enabled" in body:
            sw["ocr_handwriting_enabled"] = bool(body["ocr_handwriting_enabled"])

        filter_res = None
        msg = ""
        if "filter_unmatched_m3" in body:
            want_filter = bool(body["filter_unmatched_m3"])
            sw["filter_unmatched_m3"] = want_filter
            core.save_config({"filter_unmatched_m3": want_filter}, self.batches_root)
            filter_res = self._apply_unmatched_m3_filter_batch(active, rec_dir, want_filter)
            plan["updated_at"] = datetime.now().isoformat(timespec="seconds")
            save_json(rec_dir / "routing_plan.json", plan)
            plan = layout_cluster.build_initial_routing_plan(
                active["batch_id"], rec_dir, root=self.root, preserve_existing=True,
            )
            plan.setdefault("switches", {})["filter_unmatched_m3"] = want_filter
            plan["filter_stats"] = {
                "filtered_boxes": filter_res["filtered_boxes"],
                "affected_pages": filter_res["affected_pages"],
            }
            msg = (
                f"已开启「过滤无题号 M3 框」：过滤 {filter_res['filtered_boxes']} 个无题号杂框（可随时关闭还原）"
                if want_filter
                else f"已关闭「过滤无题号 M3 框」：恢复 {filter_res['restored_boxes']} 个未配号框"
            )

        plan["updated_at"] = datetime.now().isoformat(timespec="seconds")
        save_json(rec_dir / "routing_plan.json", plan)
        self.bus.publish({
            "source": source,
            "step": "routing_plan",
            "action": "switches",
            "status": plan.get("status") or "ready",
            "batch_id": active["batch_id"],
            "plan": plan,
            "filter_result": filter_res,
            "message": msg,
        })
        av = plan.get("active_view") or {}
        return {
            "ok": True,
            "batch_id": active["batch_id"],
            "plan": plan,
            "page": self._build_page_preview_payload(rec_dir, active["batch_id"], str(av.get("page_id") or ""), plan=plan),
            "filter_result": filter_res,
            "message": msg,
        }

    def routing_set_view(self, body: dict, source: str = "gui") -> dict:
        active, rec_dir = self._resolve_routing_batch(body.get("batch_id"))
        plan = self._load_or_init_plan(active, rec_dir, auto_cluster=True)
        assert plan is not None
        av = plan.setdefault("active_view", {})
        cid = str(body.get("cluster_id") or av.get("cluster_id") or "").strip()
        pid = str(body.get("page_id") or "").strip()
        level = str(body.get("level") or av.get("level") or "m3").strip().lower()
        if level not in ("m1", "m2", "m3", "m4", "all"):
            level = "m3"

        if cid and not pid:
            c_obj = next((c for c in (plan.get("clusters") or []) if c.get("cluster_id") == cid), None)
            if c_obj:
                pid = str(c_obj.get("representative_page_id") or (c_obj.get("page_ids") or [""])[0])
            else:
                o_obj = next((o for o in (plan.get("outliers") or []) if o.get("outlier_id") == cid), None)
                if o_obj:
                    pid = str(o_obj.get("representative_page_id") or (o_obj.get("page_ids") or [""])[0])
        if not pid:
            pid = str(av.get("page_id") or "")

        av.update({
            "cluster_id": cid,
            "page_id": pid,
            "level": level,
            "highlight_slot": str(body.get("highlight_slot") or "").strip(),
            "actor": str(body.get("actor") or source or "gui"),
            "message": str(body.get("message") or "").strip()[:160],
        })
        plan["updated_at"] = datetime.now().isoformat(timespec="seconds")
        save_json(rec_dir / "routing_plan.json", plan)
        self.bus.publish({
            "source": av["actor"],
            "step": "routing_plan",
            "action": "view",
            "status": plan.get("status") or "ready",
            "batch_id": active["batch_id"],
            "plan": plan,
            "active_view": dict(av),
            "message": av["message"],
        })
        return {
            "ok": True,
            "batch_id": active["batch_id"],
            "plan": plan,
            "page": self._build_page_preview_payload(rec_dir, active["batch_id"], pid, plan=plan),
        }

    def routing_select_slot(self, body: dict, source: str = "gui") -> dict:
        """向后兼容的单槽位选择接口，同步维护新版 distill_config.tree。"""
        active, rec_dir = self._resolve_routing_batch(body.get("batch_id"))
        plan = self._load_or_init_plan(active, rec_dir, auto_cluster=True)
        assert plan is not None

        updates = body.get("selections")
        if not isinstance(updates, list):
            updates = [body]

        changed_slots: list[str] = []
        touched_clusters: dict[str, dict] = {}
        last_cid = ""
        last_sid = ""
        for item in updates:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("cluster_id") or "").strip()
            sid = str(item.get("slot_id") or "").strip()
            c_obj = next((c for c in (plan.get("clusters") or []) if c.get("cluster_id") == cid), None)
            if not c_obj:
                raise ValueError(f"未找到版面：{cid}")
            s_obj = next((s for s in (c_obj.get("slots") or []) if s.get("slot_id") == sid), None)
            if not s_obj:
                raise ValueError(f"{c_obj.get('label') or cid} 中未找到区域：{sid}")

            if "m3_engine" in item and item["m3_engine"] is not None:
                m3_e = str(item["m3_engine"]).strip().lower()
                if m3_e not in ("yolo", "vlm_api"):
                    raise ValueError(f"无效 m3_engine：{m3_e}")
                s_obj["m3_engine"] = m3_e
            if "m4_engine" in item and item["m4_engine"] is not None:
                m4_e = str(item["m4_engine"]).strip().lower()
                if m4_e not in ("skip", "vlm_api"):
                    raise ValueError(f"无效 m4_engine：{m4_e}")
                s_obj["m4_engine"] = m4_e
            if "ai_reason" in item and item["ai_reason"] is not None:
                s_obj["ai_reason"] = str(item["ai_reason"]).strip()[:120]
            if "ai_confidence" in item and item["ai_confidence"] is not None:
                try:
                    s_obj["ai_confidence"] = round(float(item["ai_confidence"]), 3)
                except (TypeError, ValueError):
                    pass
            if isinstance(item.get("m3_classes"), list) and item["m3_classes"]:
                dc = c_obj.setdefault("distill_config", layout_cluster.default_cluster_distill_config())
                dc.setdefault("tree", {}).setdefault("m3", {})["classes"] = [
                    int(x) for x in item["m3_classes"] if int(x) in (5, 6)
                ] or [5, 6]
            changed_slots.append(f"{cid}:{sid}")
            touched_clusters[cid] = c_obj
            last_cid, last_sid = cid, sid

        for c_obj in touched_clusters.values():
            layout_cluster.sync_cluster_tree_and_slots(c_obj, source="slots")
            c_obj["distill_summary"] = layout_cluster.summarize_cluster_distill(c_obj)
            if isinstance(c_obj.get("probe"), dict):
                c_obj["probe"]["stale"] = True

        plan["estimate"] = layout_cluster.estimate_routing_cost(plan, root=self.root)
        if plan["estimate"]["selected_slots"] > 0:
            plan.setdefault("switches", {})["api_prelabel_enabled"] = True
        if last_cid:
            c_obj = next((c for c in (plan.get("clusters") or []) if c.get("cluster_id") == last_cid), None)
            av = plan.setdefault("active_view", {})
            av["cluster_id"] = last_cid
            if c_obj and av.get("page_id") not in (c_obj.get("page_ids") or []):
                av["page_id"] = c_obj.get("representative_page_id") or ""
            av["highlight_slot"] = last_sid
            av["actor"] = str(body.get("actor") or source or "gui")
            av["message"] = str(body.get("message") or "").strip()[:160]
        plan["updated_at"] = datetime.now().isoformat(timespec="seconds")
        save_json(rec_dir / "routing_plan.json", plan)

        msg = str(body.get("message") or "").strip()
        if not msg and changed_slots:
            msg = f"已更新蒸馏配置 {', '.join(changed_slots)}（预估 ¥{plan['estimate']['est_cost_cny']:.4f}）"
        self.bus.publish({
            "source": str(body.get("actor") or source or "gui"),
            "step": "routing_plan",
            "action": "select",
            "status": plan.get("status") or "ready",
            "batch_id": active["batch_id"],
            "plan": plan,
            "changed_slots": changed_slots,
            "message": msg,
        })
        return {"ok": True, "batch_id": active["batch_id"], "plan": plan, "changed_slots": changed_slots}

    def routing_update_tree(self, body: dict, source: str = "gui") -> dict:
        """新版方案 C 状态树配置入口：更新版面决策树/参考图/作用域，并支持复制到其他版面、存全局默认、模板管理与重置。"""
        active, rec_dir = self._resolve_routing_batch(body.get("batch_id"))
        plan = self._load_or_init_plan(active, rec_dir, auto_cluster=True)
        assert plan is not None

        action = str(body.get("action") or "update").strip().lower()
        cid = str(body.get("cluster_id") or (plan.get("active_view") or {}).get("cluster_id") or "").strip()
        clusters = plan.get("clusters") or []
        c_obj = next((c for c in clusters if c.get("cluster_id") == cid), clusters[0] if clusters else None)
        if not c_obj and action not in ("delete_preset",):
            raise ValueError(f"未找到版面：{cid}")

        distill_defaults = app_config.get_distill_config(root=self.root)
        msg = ""

        if action == "update":
            assert c_obj is not None
            cur_dc = copy.deepcopy(c_obj.get("distill_config") or layout_cluster.default_cluster_distill_config(distill_defaults))
            patch = body.get("distill_config") if isinstance(body.get("distill_config"), dict) else body
            for k in ("input_mode", "use_grid", "use_yolo_qno_anchor", "vlm_profile"):
                if k in patch and patch[k] is not None:
                    cur_dc[k] = patch[k]
            if isinstance(patch.get("ref_images"), dict):
                ri = cur_dc.setdefault("ref_images", {})
                for st in ("m1", "m2", "m3", "m4"):
                    if st in patch["ref_images"] and isinstance(patch["ref_images"][st], list):
                        ri[st] = patch["ref_images"][st]
            if isinstance(patch.get("tree"), dict):
                tr = cur_dc.setdefault("tree", {})
                for st in ("m1", "m2", "m3", "m4"):
                    if isinstance(patch["tree"].get(st), dict):
                        merged_node = dict(tr.get(st) or {})
                        merged_node.update(patch["tree"][st])
                        tr[st] = merged_node

            c_obj["distill_config"] = layout_cluster.normalize_cluster_distill_config(cur_dc, distill_defaults=distill_defaults)
            layout_cluster.sync_cluster_tree_and_slots(c_obj, source="tree")
            c_obj["distill_summary"] = layout_cluster.summarize_cluster_distill(c_obj)
            # 校验已有单图探测缓存是否仍然匹配当前配置
            if isinstance(c_obj.get("probe"), dict):
                p_pid = str(c_obj["probe"].get("page_id") or "")
                p_model = str(c_obj["probe"].get("vlm_model") or "")
                new_hash = layout_cluster.compute_distill_config_hash(
                    c_obj["distill_config"], cluster_id=c_obj["cluster_id"], page_id=p_pid, vlm_model=p_model,
                )
                c_obj["probe"]["stale"] = (c_obj["probe"].get("config_hash") != new_hash)
            msg = f"已更新 {c_obj['label']} 蒸馏策略：{c_obj['distill_summary']}"

        elif action == "copy_to_all":
            assert c_obj is not None
            src_dc = copy.deepcopy(c_obj.get("distill_config") or layout_cluster.default_cluster_distill_config(distill_defaults))
            copied = 0
            for target in clusters:
                if target["cluster_id"] == c_obj["cluster_id"]:
                    continue
                cloned = copy.deepcopy(src_dc)
                # 其他版面的 slot_ids 若采用 defective_only 则按各自配对缺陷自动解析
                for st in ("m2", "m3"):
                    if (cloned.get("tree") or {}).get(st, {}).get("scope") == "defective_only":
                        cloned["tree"][st]["slot_ids"] = []
                target["distill_config"] = layout_cluster.normalize_cluster_distill_config(cloned, distill_defaults=distill_defaults)
                layout_cluster.sync_cluster_tree_and_slots(target, source="tree")
                target["distill_summary"] = layout_cluster.summarize_cluster_distill(target)
                if isinstance(target.get("probe"), dict):
                    target["probe"]["stale"] = True
                copied += 1
            msg = f"已将 {c_obj['label']} 的蒸馏配置复制到其余 {copied} 个版面"

        elif action == "save_default":
            assert c_obj is not None
            dc = c_obj.get("distill_config") or layout_cluster.default_cluster_distill_config(distill_defaults)
            def_scope = (dc.get("tree") or {}).get("m3", {}).get("scope") or "defective_only"
            if def_scope not in ("defective_only", "all_zones"):
                def_scope = "defective_only"
            patch_global: dict[str, Any] = {
                "default_input_mode": dc.get("input_mode", "with_ref"),
                "use_grid": bool(dc.get("use_grid", True)),
                "use_yolo_qno_anchor": bool(dc.get("use_yolo_qno_anchor", True)),
                "default_scope": def_scope,
            }
            if body.get("max_cost_cny") is not None:
                patch_global["max_cost_cny"] = body["max_cost_cny"]
            distill_defaults = app_config.save_distill_config(patch_global, root=self.root)
            msg = f"已将「{'带参考图' if distill_defaults['default_input_mode'] == 'with_ref' else '纯提示词'}」等蒸馏参数存为全局默认（写入 config.json）"

        elif action == "save_preset":
            assert c_obj is not None
            pname = str(body.get("preset_name") or "").strip()
            if not pname:
                raise ValueError("请填写模板名称")
            dc = c_obj.get("distill_config") or layout_cluster.default_cluster_distill_config(distill_defaults)
            distill_defaults = app_config.save_distill_preset(pname, {
                "label": pname,
                "input_mode": dc.get("input_mode", "with_ref"),
                "use_grid": bool(dc.get("use_grid", True)),
                "use_yolo_qno_anchor": bool(dc.get("use_yolo_qno_anchor", True)),
                "tree": dc.get("tree") or {},
            }, root=self.root)
            msg = f"已保存跨批次蒸馏模板「{pname}」（写入 config.json）"

        elif action == "apply_preset":
            assert c_obj is not None
            pname = str(body.get("preset_name") or "").strip()
            preset = (distill_defaults.get("presets") or {}).get(pname)
            if not preset:
                raise ValueError(f"未找到蒸馏模板：{pname}")
            targets = clusters if body.get("all_clusters") else [c_obj]
            for target in targets:
                cur_dc = copy.deepcopy(target.get("distill_config") or layout_cluster.default_cluster_distill_config(distill_defaults))
                cur_dc["input_mode"] = preset.get("input_mode", "with_ref")
                cur_dc["use_grid"] = bool(preset.get("use_grid", True))
                cur_dc["use_yolo_qno_anchor"] = bool(preset.get("use_yolo_qno_anchor", True))
                cur_dc["tree"] = copy.deepcopy(preset.get("tree") or cur_dc["tree"])
                target["distill_config"] = layout_cluster.normalize_cluster_distill_config(cur_dc, distill_defaults=distill_defaults)
                layout_cluster.sync_cluster_tree_and_slots(target, source="tree")
                target["distill_summary"] = layout_cluster.summarize_cluster_distill(target)
                if isinstance(target.get("probe"), dict):
                    target["probe"]["stale"] = True
            msg = f"已套用蒸馏模板「{pname}」"

        elif action == "delete_preset":
            pname = str(body.get("preset_name") or "").strip()
            distill_defaults = app_config.delete_distill_preset(pname, root=self.root)
            msg = f"已删除蒸馏模板「{pname}」"

        elif action == "reset_yolo":
            targets = clusters if body.get("all_clusters") else ([c_obj] if c_obj else [])
            for target in targets:
                fresh = layout_cluster.default_cluster_distill_config(distill_defaults)
                target["distill_config"] = fresh
                target["probe"] = None
                for s in target.get("slots") or []:
                    s["m3_engine"] = "yolo"
                    s["m4_engine"] = "skip"
                    s["ai_reason"] = ""
                    s["ai_confidence"] = None
                layout_cluster.sync_cluster_tree_and_slots(target, source="tree")
                target["distill_summary"] = layout_cluster.summarize_cluster_distill(target)
            msg = "已恢复全本地 YOLO（0 API 调用）"

        else:
            raise ValueError(f"未知状态树操作：{action}")

        plan["estimate"] = layout_cluster.estimate_routing_cost(plan, root=self.root)
        if plan["estimate"]["total_api_calls"] > 0:
            plan.setdefault("switches", {})["api_prelabel_enabled"] = True
        plan["updated_at"] = datetime.now().isoformat(timespec="seconds")
        save_json(rec_dir / "routing_plan.json", plan)

        self.bus.publish({
            "source": source,
            "step": "routing_plan",
            "action": "tree_update",
            "status": plan.get("status") or "ready",
            "batch_id": active["batch_id"],
            "cluster_id": c_obj["cluster_id"] if c_obj else "",
            "plan": plan,
            "distill_defaults": distill_defaults,
            "message": msg,
        })
        av = plan.get("active_view") or {}
        return {
            "ok": True,
            "batch_id": active["batch_id"],
            "plan": plan,
            "page": self._build_page_preview_payload(rec_dir, active["batch_id"], str(av.get("page_id") or ""), plan=plan),
            "distill_defaults": distill_defaults,
            "message": msg,
        }

    def routing_list_refs(self, stage: str | None = None) -> dict:
        stages = [stage] if stage in ("m1", "m2", "m3", "m4") else ["m1", "m2", "m3", "m4"]
        by_stage = {st: ref_examples.list_ref_candidates(st, root=self.root, limit=8) for st in stages}
        return {
            "ok": True,
            "refs": by_stage,
            "distill_defaults": app_config.get_distill_config(root=self.root),
        }

    def routing_save_ref(self, body: dict, source: str = "gui") -> dict:
        stage = str(body.get("stage") or "").strip().lower()
        if stage not in ("m1", "m2", "m3", "m4"):
            raise ValueError("请指定参考图所属模块（m1 / m2 / m3 / m4）")
        label = str(body.get("label") or "").strip()

        raw_b64 = str(body.get("image_base64") or "").strip()
        if raw_b64:
            if "," in raw_b64 and raw_b64.lower().startswith("data:"):
                raw_b64 = raw_b64.split(",", 1)[1]
            img_bytes = base64.b64decode(raw_b64)
            boxes = body.get("boxes") if isinstance(body.get("boxes"), list) else []
            saved = ref_examples.save_custom_ref_image(stage, img_bytes, label=label, boxes=boxes, root=self.root)
            return {**saved, "refs": ref_examples.list_ref_candidates(stage, root=self.root, limit=8)}

        # 从当前批次某一页/某区域截取并保存为自定义参考图
        active, rec_dir = self._resolve_routing_batch(body.get("batch_id"))
        plan = self._load_or_init_plan(active, rec_dir, auto_cluster=True)
        results = core.read_json(rec_dir / "results.json", {}) or {}
        pages = results.get("pages") or []
        pid = str(body.get("page_id") or (plan or {}).get("active_view", {}).get("page_id") or "").strip()
        pg = next((p for p in pages if p.get("id") == pid), None)
        if not pg or not pg.get("image"):
            raise ValueError(f"未找到页面：{pid}")
        img_path = rec_dir / pg["image"]
        if not img_path.is_file():
            raise ValueError("页面图片不存在")

        with Image.open(img_path) as raw_im:
            im = raw_im.convert("RGB")
            pw, ph = im.size
            crop_rect = [0.0, 0.0, float(pw), float(ph)]
            if stage in ("m2", "m3"):
                target_cls = 1 if stage == "m2" else 4
                slot_id = str(body.get("slot_id") or "").strip()
                cl = self._find_cluster_for_page(plan, pid)
                zones = [b for b in (pg.get("boxes") or []) if int(b.get("cls", -1)) == target_cls and len(b.get("box") or []) == 4]
                chosen = None
                if cl and slot_id:
                    slist = (cl.get("choice_slots") if stage == "m2" else cl.get("slots")) or []
                    mapped = layout_cluster.match_page_slots(zones, pw, ph, slist)
                    chosen = mapped.get(slot_id)
                if not chosen and zones:
                    chosen = zones[0]
                if chosen:
                    crop_rect = [float(v) for v in chosen["box"]]
            elif stage == "m4":
                bigs = [b for b in (pg.get("boxes") or []) if int(b.get("cls", -1)) == 5 and len(b.get("box") or []) == 4]
                if bigs:
                    crop_rect = [float(v) for v in bigs[0]["box"]]

            cx1, cy1 = max(0, int(round(crop_rect[0]))), max(0, int(round(crop_rect[1])))
            cx2, cy2 = min(pw, int(round(crop_rect[2]))), min(ph, int(round(crop_rect[3])))
            cw, ch = max(1, cx2 - cx1), max(1, cy2 - cy1)
            sub_im = im.crop((cx1, cy1, cx2, cy2))
            buf = io.BytesIO()
            sub_im.save(buf, format="JPEG", quality=92)
            allowed = set(layout_cluster.STAGE_CLASSES[stage])
            yboxes = []
            for b in pg.get("boxes") or []:
                cid = int(b.get("cls", -1))
                if cid not in allowed or len(b.get("box") or []) != 4:
                    continue
                if not _box_center_in(b["box"], [float(cx1), float(cy1), float(cx2), float(cy2)], pad=8.0):
                    continue
                bx1 = max(0.0, min(float(cw), float(b["box"][0]) - cx1))
                by1 = max(0.0, min(float(ch), float(b["box"][1]) - cy1))
                bx2 = max(0.0, min(float(cw), float(b["box"][2]) - cx1))
                by2 = max(0.0, min(float(ch), float(b["box"][3]) - cy1))
                if bx2 - bx1 > 2 and by2 - by1 > 2:
                    yboxes.append([cid, (bx1 + bx2) / (2.0 * cw), (by1 + by2) / (2.0 * ch), (bx2 - bx1) / cw, (by2 - by1) / ch])

        eff_label = label or f"{pg.get('name') or pid} ({stage.upper()})"
        saved = ref_examples.save_custom_ref_image(stage, buf.getvalue(), label=eff_label, boxes=yboxes, root=self.root)
        return {**saved, "refs": ref_examples.list_ref_candidates(stage, root=self.root, limit=8)}

    def routing_probe(
        self,
        body: dict,
        source: str = "gui",
        *,
        transport: Callable | None = None,
    ) -> dict:
        """单图零污染探测：仅对当前版面代表页/指定页试跑 1 组 API，绝不修改 results.json，结果可被放量执行零扣费复用。"""
        active, rec_dir = self._resolve_routing_batch(body.get("batch_id"))
        plan = self._load_or_init_plan(active, rec_dir, auto_cluster=True)
        assert plan is not None

        cid = str(body.get("cluster_id") or (plan.get("active_view") or {}).get("cluster_id") or "").strip()
        clusters = plan.get("clusters") or []
        cl = next((c for c in clusters if c.get("cluster_id") == cid), clusters[0] if clusters else None)
        if not cl:
            return {"ok": False, "error": "当前批次没有可探测的版面"}
        if not layout_cluster.cluster_has_api_tasks(cl):
            return {"ok": False, "error": f"{cl['label']} 当前全部走本地 YOLO，请先在上方状态树点选要走 API 的层级与子项"}

        dc = cl.get("distill_config") or layout_cluster.default_cluster_distill_config()
        req_profile = str(body.get("vlm_profile") or dc.get("vlm_profile") or "").strip() or None
        if transport is not None:
            cfg = {"profile_id": "mock", "profile_label": "Mock VLM", "provider": "mock", "model": "mock-vlm", "endpoint": "http://mock", "api_key": "mock"}
            vlm_summary = {"id": "mock", "label": "Mock VLM", "provider": "mock", "model": "mock-vlm"}
        else:
            try:
                cfg, vlm_summary = self._resolve_frozen_vlm(req_profile)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if transport is None and not cfg.get("api_key"):
            return {"ok": False, "error": f"档案「{vlm_summary['label']}」尚未配置视觉大模型 API Key，请先在工作台顶栏「API」配置"}

        results = core.read_json(rec_dir / "results.json", {}) or {}
        pages_by_id = {str(p.get("id") or ""): p for p in (results.get("pages") or [])}
        pid = str(body.get("page_id") or cl.get("representative_page_id") or (cl.get("page_ids") or [""])[0]).strip()
        if pid not in (cl.get("page_ids") or []):
            pid = str(cl.get("representative_page_id") or (cl.get("page_ids") or [""])[0])
        pg = pages_by_id.get(pid)
        if not pg or pg.get("error") or not pg.get("image"):
            return {"ok": False, "error": f"目标探测页 {pid} 缺失或读图失败"}
        img_path = rec_dir / pg["image"]
        if not img_path.is_file():
            return {"ok": False, "error": f"探测页原图不存在：{pid}"}

        before_health = layout_cluster.evaluate_page_health(pg, cl.get("choice_slots"), cl.get("slots"))
        distill_defaults = app_config.get_distill_config(root=self.root)
        fs_cache = _prepare_few_shot_cache(dc, root=self.root, max_refs=int(distill_defaults.get("ref_count", 1)))

        t0 = time.perf_counter()
        out = _run_distill_on_page(
            pg, img_path, cl, dc,
            cfg=cfg, root=self.root, few_shot_cache=fs_cache, transport=transport,
        )
        total_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        after_pg = {**pg, "boxes": out["boxes"]}
        after_health = layout_cluster.evaluate_page_health(after_pg, cl.get("choice_slots"), cl.get("slots"))
        vlm_model = str(cfg.get("model") or "")
        cfg_hash = layout_cluster.compute_distill_config_hash(
            dc, cluster_id=cl["cluster_id"], page_id=pid, vlm_model=vlm_model,
        )

        probe_record = {
            "status": "passed",
            "stale": False,
            "config_hash": cfg_hash,
            "page_id": pid,
            "vlm_model": vlm_model,
            "input_mode": dc.get("input_mode", "with_ref"),
            "few_shot_used": {st: len(arr) for st, arr in fs_cache.items()},
            "cost_cny": out["cost_cny"],
            "ms": out["ms"] or total_ms,
            "counts": out["counts"],
            "calls_made": out["calls_made"],
            "before_health": before_health,
            "after_health": after_health,
            "api_boxes": out["api_boxes"],
            "merged_boxes": out["boxes"],
            "merged_items": out["items"],
            "items_changed": out["items_changed"],
            "cleared_zone_rects": out["cleared_zone_rects"],
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }
        cl["probe"] = probe_record
        cl["distill_summary"] = layout_cluster.summarize_cluster_distill(cl)
        plan["updated_at"] = probe_record["created_at"]
        save_json(rec_dir / "routing_plan.json", plan)

        b_m3 = before_health["m3"]
        a_m3 = after_health["m3"]
        b_m2 = before_health["m2"]
        a_m2 = after_health["m2"]
        msg = (
            f"单图探测完成（{cl['label']} · {pid}）："
            f"M3 配对 {b_m3['paired']}/{max(b_m3['num_total'], b_m3['big_total'], 1)} → {a_m3['paired']}/{max(a_m3['num_total'], a_m3['big_total'], 1)}"
            + (f" · M2 配对 {b_m2['paired']} → {a_m2['paired']}" if out["counts"]["m2"] else "")
            + f" · 实花 ¥{out['cost_cny']:.4f}（应用整批时本页自动复用、不重复计费）"
        )
        self.bus.publish({
            "source": source,
            "step": "routing_plan",
            "action": "probe_done",
            "status": "ready",
            "batch_id": active["batch_id"],
            "cluster_id": cl["cluster_id"],
            "page_id": pid,
            "plan": plan,
            "probe": probe_record,
            "message": msg,
        })
        return {
            "ok": True,
            "batch_id": active["batch_id"],
            "cluster_id": cl["cluster_id"],
            "page_id": pid,
            "probe": probe_record,
            "plan": plan,
            "page": self._build_page_preview_payload(rec_dir, active["batch_id"], pid, plan=plan),
            "message": msg,
        }

    def routing_auto_plan(
        self,
        body: dict,
        source: str = "gui",
        *,
        transport: Callable | None = None,
        sync: bool = False,
        pace_seconds: float = 0.2,
    ) -> dict:
        """AI 自动配置（流式输出 tok/s）：聚焦检查各版面代表页 M3 本地 YOLO 质量，直接返回并应用结构化蒸馏配置 JSON。"""
        active, rec_dir = self._resolve_routing_batch(body.get("batch_id"))
        plan = self._load_or_init_plan(active, rec_dir, auto_cluster=True)
        assert plan is not None
        clusters = [c for c in (plan.get("clusters") or []) if c.get("slots") or c.get("choice_slots")]
        if not clusters:
            return {"ok": False, "error": "当前批次没有可检查的版面区域"}

        req_profile = str(body.get("vlm_profile") or "").strip() or None
        if transport is not None:
            cfg = {"profile_id": "mock", "profile_label": "Mock VLM", "provider": "mock", "model": "mock-vlm", "endpoint": "http://mock", "api_key": "mock"}
            vlm_summary = {"id": "mock", "label": "Mock VLM", "provider": "mock", "model": "mock-vlm"}
        else:
            try:
                cfg, vlm_summary = self._resolve_frozen_vlm(req_profile)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if transport is None and not cfg.get("api_key"):
            return {"ok": False, "error": f"档案「{vlm_summary['label']}」尚未配置视觉大模型 API Key，请先在工作台顶栏「API」配置"}

        with self._lock:
            if self.routing_job.get("running"):
                return {"ok": False, "error": "当前已有蒸馏配置或 API 标框任务运行中，请稍候"}
            self._routing_cancel.clear()
            self.routing_job = {
                "running": True,
                "kind": "auto_plan",
                "batch_id": active["batch_id"],
                "vlm_profile": vlm_summary,
                "total": len(clusters),
                "done": 0,
                "tokens": 0,
                "tok_per_sec": 0.0,
                "cost_cny": 0.0,
                "status": "running",
                "message": f"AI 正在分析 {len(clusters)} 个版面的本地 M3 效果...",
                "logs": [f"[{core.now_str()}] 启动 AI 自动配置（模型：{vlm_summary['label']} / {vlm_summary['model']}，共 {len(clusters)} 个版面）"],
                "errors": [],
            }

        def _run() -> dict:
            price = resolve_vlm_price(cfg, root=self.root)
            results = core.read_json(rec_dir / "results.json", {}) or {}
            pages_by_id = {str(p.get("id") or ""): p for p in (results.get("pages") or [])}
            total_cost = 0.0
            api_recommended = 0

            def _call_auto_plan_vlm(cid: str, user_txt: str, img_bytes: bytes) -> dict:
                def _on_delta(ev: dict):
                    tps = float(ev.get("tok_per_sec") or 0.0)
                    toks = int(ev.get("tokens") or 0)
                    elapsed_s = float(ev.get("elapsed_s") or 0.0)
                    with self._lock:
                        self.routing_job["tokens"] = toks
                        self.routing_job["tok_per_sec"] = tps
                        self.routing_job["message"] = (
                            f"AI 分析中 · {tps:.1f} tok/s" if tps > 0 else "AI 连接模型分析中..."
                        )
                        snap_now = self.routing_job_snapshot()
                    self.bus.publish({
                        "source": "ai",
                        "step": "routing_plan",
                        "action": "auto_plan_stream",
                        "status": "running",
                        "batch_id": active["batch_id"],
                        "cluster_id": cid,
                        "stage": str(ev.get("stage") or "streaming"),
                        "tokens": toks,
                        "tok_per_sec": tps,
                        "elapsed_s": elapsed_s,
                        "routing_job": snap_now,
                        "message": snap_now["message"],
                    })

                if transport is None:
                    return _stream_vlm_transport(
                        cfg, AUTO_PLAN_SYSTEM_PROMPT, user_txt, img_bytes, on_delta=_on_delta,
                    )
                try:
                    sig = inspect.signature(transport)
                    params = sig.parameters
                    has_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                    if "on_delta" in params or has_kw:
                        return transport(cfg, AUTO_PLAN_SYSTEM_PROMPT, user_txt, img_bytes, on_delta=_on_delta)
                except (TypeError, ValueError):
                    pass
                return transport(cfg, AUTO_PLAN_SYSTEM_PROMPT, user_txt, img_bytes)

            for idx, cl in enumerate(clusters):
                if self._routing_cancel.is_set():
                    break
                cid = cl["cluster_id"]
                rep_pid = cl.get("representative_page_id") or (cl.get("page_ids") or [""])[0]
                rep_page = pages_by_id.get(rep_pid)
                if not rep_page or not rep_page.get("image"):
                    continue
                img_path = rec_dir / rep_page["image"]
                if not img_path.is_file():
                    continue

                self.routing_set_view({
                    "batch_id": active["batch_id"],
                    "cluster_id": cid,
                    "page_id": rep_pid,
                    "level": "m3",
                    "highlight_slot": "",
                    "actor": "ai",
                    "message": f"AI 正在检查 {cl['label']}（{cl['count']} 页）M3 标框质量...",
                }, source="ai")
                self.bus.publish({
                    "source": "ai",
                    "step": "routing_plan",
                    "action": "scan_start",
                    "status": "running",
                    "batch_id": active["batch_id"],
                    "cluster_id": cid,
                    "page_id": rep_pid,
                    "message": f"正在分析 {cl['label']} M3 质量...",
                })

                try:
                    if cl.get("slots"):
                        img_bytes = _render_auto_plan_overlay(img_path, rep_page, cl["slots"])
                        slot_summary = "; ".join(
                            f"{s['slot_id']}({s.get('display_name') or s['slot_id']}: {(s.get('health') or {}).get('reason') or '未知'}, "
                            f"当前页大题号{(s.get('health') or {}).get('num_cnt', 0)}/大题框{(s.get('health') or {}).get('big_cnt', 0)})"
                            for s in cl["slots"]
                        )
                        user_txt = (
                            f"当前为 {cl['label']}（共 {cl['count']} 页），各非选区整批统计：{slot_summary}。"
                            "请判断哪些区域保留 yolo、哪些需要 M3 API 蒸馏及类别，仅输出 JSON："
                        )
                        resp = _call_auto_plan_vlm(cid, user_txt, img_bytes)
                        usage = resp.get("usage") or {}
                        cost = _compute_cost_cny(usage, price)
                        total_cost = round(total_cost + cost, 6)
                        if resp.get("tok_per_sec") is not None:
                            with self._lock:
                                self.routing_job["tok_per_sec"] = float(resp.get("tok_per_sec") or 0.0)
                                self.routing_job["tokens"] = int(resp.get("tokens") or 0)
                        parsed, _ = tolerant_json(str(resp.get("content") or ""))
                        slot_decisions = (parsed.get("slots") if isinstance(parsed, dict) else []) or []

                        valid_sids = {s["slot_id"]: s for s in cl["slots"]}
                        for dec in slot_decisions:
                            if not isinstance(dec, dict) or self._routing_cancel.is_set():
                                continue
                            sid = str(dec.get("slot_id") or "").strip()
                            if sid not in valid_sids:
                                continue
                            m3_e = "vlm_api" if str(dec.get("m3_engine") or "").strip().lower() == "vlm_api" else "yolo"
                            m4_e = "vlm_api" if str(dec.get("m4_engine") or "").strip().lower() == "vlm_api" else "skip"
                            reason = str(dec.get("reason") or ("建议 M3 补框" if m3_e == "vlm_api" else "本地 YOLO 完整")).strip()[:100]
                            conf = dec.get("confidence")
                            m3_cls = dec.get("m3_classes") if isinstance(dec.get("m3_classes"), list) else None
                            if m3_e == "vlm_api":
                                api_recommended += 1
                            if pace_seconds > 0:
                                time.sleep(min(0.25, pace_seconds))
                            disp_name = valid_sids[sid].get("display_name") or sid
                            sel_msg = f"AI 配置 {disp_name} → {'M3 API' if m3_e == 'vlm_api' else '本地 YOLO'}（{reason}）"
                            sel_res = self.routing_select_slot({
                                "batch_id": active["batch_id"],
                                "cluster_id": cid,
                                "slot_id": sid,
                                "m3_engine": m3_e,
                                "m4_engine": m4_e,
                                "m3_classes": m3_cls,
                                "ai_reason": reason,
                                "ai_confidence": conf,
                                "actor": "ai",
                                "message": sel_msg,
                            }, source="ai")
                            self.bus.publish({
                                "source": "ai",
                                "step": "routing_plan",
                                "action": "tree_step",
                                "status": "running",
                                "batch_id": active["batch_id"],
                                "cluster_id": cid,
                                "stage": "m4" if m4_e == "vlm_api" else "m3",
                                "slot_id": sid,
                                "engine": m3_e,
                                "reason": reason,
                                "plan": sel_res.get("plan"),
                                "message": sel_msg,
                            })
                except Exception as exc:
                    with self._lock:
                        self.routing_job["errors"].append(f"{cid}: {exc}")

                with self._lock:
                    self.routing_job["done"] = idx + 1
                    self.routing_job["cost_cny"] = total_cost
                    self.routing_job["logs"].append(f"[{core.now_str()}] 已评估 {cl['label']}（累计花费 ¥{total_cost:.4f}）")

            latest = self._load_or_init_plan(active, rec_dir, auto_cluster=False)
            est = (latest or {}).get("estimate") or {}
            if api_recommended > 0:
                fin_msg = (
                    f"AI 已配置 {api_recommended} 个待蒸馏区（预计 {est.get('total_api_calls', 0)} 次调用 · ¥{est.get('est_cost_cny', 0):.4f}），"
                    "可点击「开始蒸馏」或先点画布区域试跑单页。"
                )
            else:
                fin_msg = "本地 YOLO 已完整，无需 API 蒸馏（如需局部微调可直接在画布点击对应区域）。"
            with self._lock:
                self.routing_job.update({
                    "running": False,
                    "status": "done",
                    "cost_cny": total_cost,
                    "api_recommended": api_recommended,
                    "message": fin_msg,
                })
                self.routing_job["logs"].append(f"[{core.now_str()}] {fin_msg}")
                final_snap = self.routing_job_snapshot()
            self.bus.publish({
                "source": "ai",
                "step": "routing_plan",
                "action": "auto_plan_done",
                "status": "ready",
                "batch_id": active["batch_id"],
                "api_recommended": api_recommended,
                "plan": latest,
                "routing_job": final_snap,
                "message": fin_msg,
            })
            return {"ok": True, "plan": latest, "cost_cny": total_cost, "api_recommended": api_recommended, "message": fin_msg}

        if sync:
            return _run()
        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "started": True, "batch_id": active["batch_id"], "routing_job": self.routing_job_snapshot()}

    def routing_execute(
        self,
        body: dict,
        source: str = "gui",
        *,
        transport: Callable | None = None,
        sync: bool = False,
    ) -> dict:
        """批量增量 API 蒸馏执行器：全四级细粒度替换、逐页实时原子落盘 results.json、SSE 实时推页并自动复用匹配的单图探测结果。"""
        active, rec_dir = self._resolve_routing_batch(body.get("batch_id"))
        plan = self._load_or_init_plan(active, rec_dir, auto_cluster=True)
        assert plan is not None

        only_cluster_id = str(body.get("cluster_id") or "").strip() if body.get("scope") == "cluster" else ""
        target_clusters = []
        for cl in plan.get("clusters") or []:
            if only_cluster_id and cl.get("cluster_id") != only_cluster_id:
                continue
            if layout_cluster.cluster_has_api_tasks(cl):
                target_clusters.append(cl)
        if not target_clusters:
            return {"ok": False, "error": "当前未选择任何需要蒸馏的区域或模型（请先点击画布区域配置，或点击「AI 自动配置」）"}

        req_profile = str(body.get("vlm_profile") or "").strip() or None
        if transport is not None:
            cfg = {"profile_id": "mock", "profile_label": "Mock VLM", "provider": "mock", "model": "mock-vlm", "endpoint": "http://mock", "api_key": "mock"}
            vlm_summary = {"id": "mock", "label": "Mock VLM", "provider": "mock", "model": "mock-vlm"}
        else:
            try:
                cfg, vlm_summary = self._resolve_frozen_vlm(req_profile)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if transport is None and not cfg.get("api_key"):
            return {"ok": False, "error": f"档案「{vlm_summary['label']}」尚未配置视觉大模型 API Key，请先在工作台顶栏「API」配置"}

        distill_defaults = app_config.get_distill_config(root=self.root)
        max_cost = max(0.0, float(body.get("max_cost_cny") or 0.0))
        concurrency = max(1, min(12, int(body.get("concurrency") or core.get_infer_settings(self.batches_root).get("api_concurrency") or 4)))
        m3_mode_override = str(body.get("m3_mode") or "").strip() or None

        # 预构建各版面的确定性 Few-Shot 参考图前缀缓存（同版面共享相同前缀字节，命中 Prefix Cache）
        fs_by_cluster: dict[str, dict[str, list[dict]]] = {}
        page_tasks: list[tuple[str, dict]] = []
        for cl in target_clusters:
            dc = cl.get("distill_config") or layout_cluster.default_cluster_distill_config(distill_defaults)
            fs_by_cluster[cl["cluster_id"]] = _prepare_few_shot_cache(
                dc, root=self.root, max_refs=int(distill_defaults.get("ref_count", 1)),
            )
            for pid in cl.get("page_ids") or []:
                page_tasks.append((pid, cl))

        with self._lock:
            if self.routing_job.get("running"):
                return {"ok": False, "error": "当前已有蒸馏标框任务运行中"}
            self._routing_cancel.clear()
            self.routing_job = {
                "running": True,
                "kind": "execute",
                "batch_id": active["batch_id"],
                "vlm_profile": vlm_summary,
                "total": len(page_tasks),
                "done": 0,
                "succeeded": 0,
                "failed": 0,
                "reused_probe_pages": 0,
                "m1_boxes_added": 0,
                "m2_boxes_added": 0,
                "m3_boxes_added": 0,
                "m4_boxes_added": 0,
                "cost_cny": 0.0,
                "max_cost_cny": max_cost,
                "stopped_by": "",
                "last_page_id": "",
                "completed_pages": [],
                "status": "running",
                "message": f"正在蒸馏 {len(page_tasks)} 页...",
                "logs": [f"[{core.now_str()}] 开始流式 API 蒸馏（锁定模型：{vlm_summary['label']} / {vlm_summary['model']}，{len(page_tasks)} 页，并发 {concurrency}）"],
                "errors": [],
            }

        def _run() -> dict:
            results_path = rec_dir / "results.json"
            results = json.loads(results_path.read_text(encoding="utf-8"))
            pages_by_id = {str(p.get("id") or ""): p for p in (results.get("pages") or [])}
            res_lock = threading.Lock()
            stop_flag = threading.Event()
            vlm_model = str(cfg.get("model") or "")

            def _sync_stats_and_flush_locked():
                """在已持有 res_lock 内刷新 stats 并原子写盘 results.json，让 8904 与画布实时立即可见。"""
                stats = results.get("stats")
                if isinstance(stats, dict):
                    all_items = [it for p in (results.get("pages") or []) for it in (p.get("items") or [])]
                    stats["fill_items"] = sum(1 for it in all_items if it.get("kind") == "fill")
                    stats["items_with_transcription"] = sum(1 for it in all_items if "transcription" in it and it.get("transcription"))
                save_json(results_path, results)

            def _process_page(pid: str, cl: dict):
                if stop_flag.is_set() or self._routing_cancel.is_set():
                    return
                pg = pages_by_id.get(pid)
                if not pg or pg.get("error") or not pg.get("image"):
                    with res_lock:
                        self.routing_job["done"] += 1
                    return
                img_path = rec_dir / pg["image"]
                if not img_path.is_file():
                    with res_lock:
                        self.routing_job["done"] += 1
                    return

                dc = cl.get("distill_config") or layout_cluster.default_cluster_distill_config(distill_defaults)
                reused_probe = False
                page_ok = False
                page_counts: dict[str, int] = {"m1": 0, "m2": 0, "m3": 0, "m4": 0}
                page_flushed = False
                try:
                    # 优先零重复扣费复用匹配的单图探测结果
                    probe = cl.get("probe")
                    expected_hash = layout_cluster.compute_distill_config_hash(
                        dc, cluster_id=cl["cluster_id"], page_id=pid, vlm_model=vlm_model,
                    )
                    if (
                        isinstance(probe, dict)
                        and probe.get("status") == "passed"
                        and not probe.get("stale")
                        and probe.get("page_id") == pid
                        and probe.get("config_hash") == expected_hash
                        and isinstance(probe.get("merged_boxes"), list)
                        and not m3_mode_override
                    ):
                        out = {
                            "boxes": copy.deepcopy(probe["merged_boxes"]),
                            "items": copy.deepcopy(probe.get("merged_items") or pg.get("items") or []),
                            "items_changed": bool(probe.get("items_changed", False)),
                            "cleared_zone_rects": list(probe.get("cleared_zone_rects") or []),
                            "counts": dict(probe.get("counts") or {"m1": 0, "m2": 0, "m3": 0, "m4": 0}),
                            "cost_cny": 0.0,
                        }
                        reused_probe = True
                    else:
                        out = _run_distill_on_page(
                            pg, img_path, cl, dc,
                            cfg=cfg,
                            root=self.root,
                            few_shot_cache=fs_by_cluster.get(cl["cluster_id"]),
                            transport=transport,
                            stop_flag=stop_flag,
                            cancel_event=self._routing_cancel,
                            m3_mode_override=m3_mode_override,
                        )

                    with res_lock:
                        pg["boxes"] = out["boxes"]
                        if out["items_changed"]:
                            pg["items"] = out["items"]
                        if out.get("cleared_zone_rects"):
                            for zrect in out["cleared_zone_rects"]:
                                if pg.get("_filtered_unmatched_boxes"):
                                    pg["_filtered_unmatched_boxes"] = [
                                        b for b in pg["_filtered_unmatched_boxes"]
                                        if not (len(b.get("box") or []) == 4 and _box_center_in(b["box"], zrect, pad=8.0))
                                    ]
                                if pg.get("_filtered_unmatched_items"):
                                    pg["_filtered_unmatched_items"] = [
                                        it for it in pg["_filtered_unmatched_items"]
                                        if not (len(it.get("box") or []) == 4 and _box_center_in(it["box"], zrect, pad=8.0))
                                    ]
                        page_file = rec_dir / "pages" / f"{pid}.json"
                        if page_file.is_file():
                            try:
                                pf = json.loads(page_file.read_text(encoding="utf-8"))
                                pf["boxes"] = pg["boxes"]
                                if out["items_changed"]:
                                    pf["items"] = pg["items"]
                                if "_filtered_unmatched_boxes" in pg:
                                    pf["_filtered_unmatched_boxes"] = pg["_filtered_unmatched_boxes"]
                                if "_filtered_unmatched_items" in pg:
                                    pf["_filtered_unmatched_items"] = pg["_filtered_unmatched_items"]
                                save_json(page_file, pf)
                            except Exception:
                                pass
                        # 逐页原子落盘 results.json，确保 8904 与画布收到 SSE 的瞬间就能读到最新框！
                        _sync_stats_and_flush_locked()
                        page_flushed = True
                        page_ok = True
                        cnts = out["counts"]
                        page_counts = {k: int(cnts.get(k, 0)) for k in ("m1", "m2", "m3", "m4")}
                        self.routing_job["succeeded"] += 1
                        if reused_probe:
                            self.routing_job["reused_probe_pages"] += 1
                        self.routing_job["m1_boxes_added"] += page_counts["m1"]
                        self.routing_job["m2_boxes_added"] += page_counts["m2"]
                        self.routing_job["m3_boxes_added"] += page_counts["m3"]
                        self.routing_job["m4_boxes_added"] += page_counts["m4"]
                        self.routing_job["cost_cny"] = round(self.routing_job["cost_cny"] + float(out.get("cost_cny") or 0.0), 6)
                        self.routing_job["done"] += 1
                        self.routing_job["last_page_id"] = pid
                        self.routing_job["completed_pages"].append(pid)
                        if max_cost > 0 and self.routing_job["cost_cny"] >= max_cost:
                            self.routing_job["stopped_by"] = "budget"
                            stop_flag.set()
                        snap = self.routing_job_snapshot()
                except Exception as exc:
                    with res_lock:
                        self.routing_job["failed"] += 1
                        self.routing_job["done"] += 1
                        self.routing_job["errors"].append(f"{pid}: {exc}")
                        snap = self.routing_job_snapshot()

                self.bus.publish({
                    "source": source,
                    "step": "routing_plan",
                    "action": "execute_progress",
                    "status": "running",
                    "batch_id": active["batch_id"],
                    "cluster_id": cl["cluster_id"],
                    "page_id": pid,
                    "page_ok": page_ok,
                    "page_counts": page_counts,
                    "flushed": page_flushed,
                    "routing_job": snap,
                    "message": f"蒸馏中 {snap['done']}/{snap['total']} 页（{pid} · 新增 {snap['m1_boxes_added'] + snap['m2_boxes_added'] + snap['m3_boxes_added'] + snap['m4_boxes_added']} 框 · ¥{snap['cost_cny']:.4f}）",
                })

            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futs = [pool.submit(_process_page, pid, cl) for pid, cl in page_tasks]
                for fut in as_completed(futs):
                    fut.result()
                    if self._routing_cancel.is_set() and not self.routing_job.get("stopped_by"):
                        self.routing_job["stopped_by"] = "cancelled"
                        stop_flag.set()

            with res_lock:
                _sync_stats_and_flush_locked()

            exec_summary = {
                "finished_at": datetime.now().isoformat(timespec="seconds"),
                "succeeded": self.routing_job["succeeded"],
                "failed": self.routing_job["failed"],
                "reused_probe_pages": self.routing_job["reused_probe_pages"],
                "m1_boxes_added": self.routing_job["m1_boxes_added"],
                "m2_boxes_added": self.routing_job["m2_boxes_added"],
                "m3_boxes_added": self.routing_job["m3_boxes_added"],
                "m4_boxes_added": self.routing_job["m4_boxes_added"],
                "cost_cny": self.routing_job["cost_cny"],
                "stopped_by": self.routing_job["stopped_by"],
            }
            latest_plan = self._load_or_init_plan(active, rec_dir, auto_cluster=False) or plan
            # 批量写入完成后立即刷新各版面 1:1 配对健康状态！
            for cl in latest_plan.get("clusters") or []:
                layout_cluster.recompute_cluster_health(cl, pages_by_id)
                cl["distill_summary"] = layout_cluster.summarize_cluster_distill(cl)
            latest_plan["estimate"] = layout_cluster.estimate_routing_cost(latest_plan, root=self.root)
            latest_plan["last_execution"] = exec_summary
            latest_plan["status"] = "done"
            latest_plan["updated_at"] = exec_summary["finished_at"]
            save_json(rec_dir / "routing_plan.json", latest_plan)

            parts = []
            for lbl, key in (("M1", "m1_boxes_added"), ("M2", "m2_boxes_added"), ("M3", "m3_boxes_added"), ("M4", "m4_boxes_added")):
                if exec_summary[key]:
                    parts.append(f"{lbl} +{exec_summary[key]}")
            reuse_note = f"（复用 {exec_summary['reused_probe_pages']} 页试跑，零重复扣费）" if exec_summary["reused_probe_pages"] else ""
            msg = (
                f"蒸馏完成：已处理 {exec_summary['succeeded']}/{len(page_tasks)} 页"
                + (f"，新增 {' / '.join(parts)} 框" if parts else "")
                + f"，实花 ¥{exec_summary['cost_cny']:.4f}{reuse_note}。"
            )
            with self._lock:
                self.routing_job.update({"running": False, "status": "done", "message": msg})
                self.routing_job["logs"].append(f"[{core.now_str()}] {msg}")
                final_snap = self.routing_job_snapshot()
            self.bus.publish({
                "source": source,
                "step": "routing_plan",
                "action": "execute_done",
                "status": "done",
                "batch_id": active["batch_id"],
                "plan": latest_plan,
                "routing_job": final_snap,
                "message": msg,
            })
            return {"ok": True, "plan": latest_plan, "execution": exec_summary, "message": msg}

        if sync:
            return _run()
        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "started": True, "batch_id": active["batch_id"], "routing_job": self.routing_job_snapshot()}

    def routing_stop(self) -> dict:
        self._routing_cancel.set()
        with self._lock:
            if not self.routing_job.get("running"):
                return {"ok": True, "message": "当前没有运行中的蒸馏标框任务"}
            self.routing_job["stopped_by"] = "cancelled"
        return {"ok": True, "message": "已发送中止信号，待当前并发请求返回后安全保存"}
