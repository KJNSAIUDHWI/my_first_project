# -*- coding: utf-8 -*-
"""工作台 Step 3 分层路由规划、AI 自动选区与增量 API 标框蒸馏 Mixin（CLI/GUI 同构）。"""
from __future__ import annotations

import io
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Callable

from PIL import Image, ImageDraw, ImageFont

from apps.workbench import core
from engine import layout_cluster
from engine.vlm_client import load_vlm_config, save_json, tolerant_json
from training.vlm_box_infer import (
    _compute_cost_cny,
    _default_vlm_transport,
    infer_m3_vlm_on_image,
    infer_m4_vlm_on_image,
    pad_thin_crop_bounds,
    resolve_vlm_price,
)

AUTO_PLAN_SYSTEM_PROMPT = """你是试卷版面质检与蒸馏路由专家。
你看到的是一张同版面试卷簇的代表页：
- **蓝色粗框 + 标签（z1, z2, ...）** 是 M1 识别出的各个「非选答题区」槽位；
- **绿色细框** 是当前免费本地 M3 YOLO 在这些区内切出的「单题框」。

请你逐一检查每一个蓝色槽位（z1, z2, ...），判断该槽位内当前的**本地 M3 YOLO（绿色框）**是否已经足够好用：
1. 如果绿框已经完整、准确地包住了该区内所有大题（没有明显漏题、没有把多道题粘在一起、没有把右侧电路图/实验图/跨栏填空截断），则该槽位**保留本地 YOLO**（`m3_engine: "yolo"`，省钱！）。
2. 只有当该槽位内的绿框出现**明显漏题、错切、同题出现多个重叠框/半截框、多题合并、严重截断附图或几乎没框出来**时，才将该槽位切换为 **API 蒸馏标框**（`m3_engine: "vlm_api"`）。
3. **重要领域规则**：试卷中的「作图题」（如“四、作图题”）在 M1 阶段是刻意不画蓝框的，**绝不要因为作图题没有蓝框而报错或误选其他槽位**。
4. 默认不开启 M4（`m4_engine: "skip"`），除非用户明确要求或该题是极复杂多空实验题需要额外视觉细框。

严格返回合法 JSON，不要输出多余说明：
{"slots":[{"slot_id":"z1","m3_engine":"yolo","m4_engine":"skip","confidence":0.92,"reason":"15字以内简短中文理由"}]}"""


def _load_font(size: int = 18):
    for fp in (r"C:\Windows\Fonts\msyhbd.ttc", r"C:\Windows\Fonts\msyh.ttc"):
        if Path(fp).is_file():
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _render_auto_plan_overlay(img_path: Path, page: dict, slots: list[dict]) -> bytes:
    """将代表页的 M1 槽位（蓝框 + z1/z2 编号）与现有本地 M3 框（绿框）绘制为紧凑预览图供 VLM 质检。"""
    with Image.open(img_path) as raw_im:
        im = raw_im.convert("RGB")
        orig_w, orig_h = im.size
        max_side = 1280
        scale = min(1.0, max_side / max(1, max(orig_w, orig_h)))
        if scale < 1.0:
            im = im.resize((max(1, int(orig_w * scale)), max(1, int(orig_h * scale))), Image.Resampling.BILINEAR)
        draw = ImageDraw.Draw(im)
        font = _load_font(max(14, int(20 * scale)))

        # 先画当前 M3 单题框（绿框）
        for b in page.get("boxes") or []:
            if int(b.get("cls", -1)) == 5 and len(b.get("box") or []) == 4:
                x1, y1, x2, y2 = [v * scale for v in b["box"]]
                draw.rectangle([x1, y1, x2, y2], outline=(22, 163, 74), width=3)

        # 再画 M1 槽位框（蓝色粗框 + z1/z2 大号标签）
        fills = [b for b in (page.get("boxes") or []) if int(b.get("cls", -1)) == 4 and len(b.get("box") or []) == 4]
        matched = layout_cluster.match_page_slots(fills, orig_w, orig_h, slots)
        for s in slots:
            sid = s["slot_id"]
            box = (matched.get(sid) or {}).get("box") or s.get("medoid_box")
            if not box or len(box) != 4:
                continue
            x1, y1, x2, y2 = [v * scale for v in box]
            draw.rectangle([x1, y1, x2, y2], outline=(37, 99, 235), width=4)
            tag = f"{sid} ({s.get('label') or sid})"
            tb = draw.textbbox((0, 0), tag, font=font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            draw.rectangle([x1, max(0, y1 - th - 6), x1 + tw + 10, max(th + 6, y1)], fill=(37, 99, 235))
            draw.text((x1 + 5, max(2, y1 - th - 4)), tag, fill=(255, 255, 255), font=font)

        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=85)
        return buf.getvalue()


def _box_center_in(box: list[float], region: list[float]) -> bool:
    cx = (float(box[0]) + float(box[2])) * 0.5
    cy = (float(box[1]) + float(box[3])) * 0.5
    return float(region[0]) <= cx <= float(region[2]) and float(region[1]) <= cy <= float(region[3])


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
                    loaded["estimate"] = layout_cluster.estimate_routing_cost(loaded, root=self.root)
                    plan = loaded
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

    def _build_page_preview_payload(self, rec_dir: Path, batch_id: str, page_id: str) -> dict | None:
        results = core.read_json(rec_dir / "results.json", {}) or {}
        pages = results.get("pages") or []
        pg = next((p for p in pages if p.get("id") == page_id), None)
        if pg is None and pages:
            pg = pages[0]
        if pg is None:
            return None
        return {
            "page_id": pg.get("id") or "",
            "name": pg.get("name") or "",
            "width": int(pg.get("width") or 0),
            "height": int(pg.get("height") or 0),
            "status": pg.get("status") or "",
            "image_url": f"/api/routing/page-image?batch_id={batch_id}&page_id={pg.get('id') or ''}",
            "boxes": pg.get("boxes") or [],
            "items_count": len(pg.get("items") or []),
            "transcribed_count": sum(1 for it in (pg.get("items") or []) if "transcription" in it),
        }

    def routing_get_plan(self, batch_id: str | None = None, auto_cluster: bool = True) -> dict:
        try:
            active, rec_dir = self._resolve_routing_batch(batch_id)
        except Exception as exc:
            return {"ok": False, "error": str(exc), "plan": None, "routing_job": self.routing_job_snapshot()}
        plan = self._load_or_init_plan(active, rec_dir, auto_cluster=auto_cluster)
        if not plan:
            return {"ok": True, "batch_id": active["batch_id"], "plan": None, "page": None, "routing_job": self.routing_job_snapshot()}
        av = plan.get("active_view") or {}
        page_payload = self._build_page_preview_payload(rec_dir, active["batch_id"], str(av.get("page_id") or ""))
        return {
            "ok": True,
            "batch_id": active["batch_id"],
            "plan": plan,
            "page": page_payload,
            "routing_job": self.routing_job_snapshot(),
        }

    def routing_cluster(self, batch_id: str | None = None, preserve_existing: bool = True, source: str = "gui") -> dict:
        active, rec_dir = self._resolve_routing_batch(batch_id)
        plan = layout_cluster.build_initial_routing_plan(
            active["batch_id"], rec_dir, root=self.root, preserve_existing=preserve_existing,
        )
        msg = f"版面聚类完成：{len(plan.get('clusters') or [])} 个版面簇（有效 {plan['valid_pages']}/{plan['total_pages']} 页）"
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
            "page": self._build_page_preview_payload(rec_dir, active["batch_id"], str(av.get("page_id") or "")),
            "message": msg,
        }

    def _apply_unmatched_m3_filter_batch(self, active: dict, rec_dir: Path, enabled: bool) -> dict:
        """对当前批次 results.json 与 pages/*.json 执行可逆无题号 M3 框过滤/还原，并刷新聚类槽位均值。"""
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
            # 先把最新开关落盘，再刷新聚类槽位里的本地 M3 均题数（保留全部已有选区与开关）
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
            "page": self._build_page_preview_payload(rec_dir, active["batch_id"], str(av.get("page_id") or "")),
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

        # 切换簇但未显式指定 page_id 时，自动跳到该簇的代表页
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
            "page": self._build_page_preview_payload(rec_dir, active["batch_id"], pid),
        }

    def routing_select_slot(self, body: dict, source: str = "gui") -> dict:
        active, rec_dir = self._resolve_routing_batch(body.get("batch_id"))
        plan = self._load_or_init_plan(active, rec_dir, auto_cluster=True)
        assert plan is not None

        updates = body.get("selections")
        if not isinstance(updates, list):
            updates = [body]

        changed_slots: list[str] = []
        last_cid = ""
        last_sid = ""
        for item in updates:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("cluster_id") or "").strip()
            sid = str(item.get("slot_id") or "").strip()
            c_obj = next((c for c in (plan.get("clusters") or []) if c.get("cluster_id") == cid), None)
            if not c_obj:
                raise ValueError(f"未找到版面簇：{cid}")
            s_obj = next((s for s in (c_obj.get("slots") or []) if s.get("slot_id") == sid), None)
            if not s_obj:
                raise ValueError(f"版面簇 {cid} 中未找到槽位：{sid}")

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
            changed_slots.append(f"{cid}:{sid}")
            last_cid, last_sid = cid, sid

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
            msg = f"已更新蒸馏选区 {', '.join(changed_slots)}（预估 ¥{plan['estimate']['est_cost_cny']:.4f}）"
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

    def routing_auto_plan(
        self,
        body: dict,
        source: str = "gui",
        *,
        transport: Callable | None = None,
        sync: bool = False,
        pace_seconds: float = 0.35,
    ) -> dict:
        """方法 3：调用视觉大模型逐簇审阅代表页上的本地 YOLO 框，通过同构事件逐步高亮映射到 GUI。"""
        active, rec_dir = self._resolve_routing_batch(body.get("batch_id"))
        plan = self._load_or_init_plan(active, rec_dir, auto_cluster=True)
        assert plan is not None
        clusters = [c for c in (plan.get("clusters") or []) if c.get("slots")]
        if not clusters:
            return {"ok": False, "error": "当前批次没有非选答题区槽位需要 AI 选区"}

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
                return {"ok": False, "error": "当前已有蒸馏选区或 API 标框任务运行中，请稍候"}
            self._routing_cancel.clear()
            self.routing_job = {
                "running": True,
                "kind": "auto_plan",
                "batch_id": active["batch_id"],
                "vlm_profile": vlm_summary,
                "total": len(clusters),
                "done": 0,
                "cost_cny": 0.0,
                "status": "running",
                "message": f"AI 正在审阅 {len(clusters)} 个版面簇代表页...",
                "logs": [f"[{core.now_str()}] 启动 AI 自动选区（锁定模型：{vlm_summary['label']} / {vlm_summary['model']}，共 {len(clusters)} 个版面簇）"],
                "errors": [],
            }

        def _run() -> dict:
            tx = transport or _default_vlm_transport
            price = resolve_vlm_price(cfg, root=self.root)
            results = core.read_json(rec_dir / "results.json", {}) or {}
            pages_by_id = {str(p.get("id") or ""): p for p in (results.get("pages") or [])}
            total_cost = 0.0
            api_recommended = 0

            # 打开 Switch 1 面板，确保用户亲眼看到 AI 操作全过程
            self.routing_set_switches({"batch_id": active["batch_id"], "api_prelabel_enabled": True}, source="ai")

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
                    "message": f"AI 正在检查 {cl['label']}（{cl['count']} 页）代表页的本地 M3 框...",
                }, source="ai")

                try:
                    img_bytes = _render_auto_plan_overlay(img_path, rep_page, cl["slots"])
                    slot_summary = ", ".join(
                        f"{s['slot_id']}(本地M3约{s.get('m3_yolo_count_avg', 0)}框)" for s in cl["slots"]
                    )
                    user_txt = f"当前为 {cl['label']}（共 {cl['count']} 页），包含非选答题区槽位：{slot_summary}。请判断哪些槽位保留 yolo、哪些需要切 vlm_api，只返回 JSON："
                    resp = tx(cfg, AUTO_PLAN_SYSTEM_PROMPT, user_txt, img_bytes)
                    usage = resp.get("usage") or {}
                    cost = _compute_cost_cny(usage, price)
                    total_cost = round(total_cost + cost, 6)
                    parsed, _ = tolerant_json(str(resp.get("content") or ""))
                    slot_decisions = (parsed.get("slots") if isinstance(parsed, dict) else []) or []

                    valid_sids = {s["slot_id"] for s in cl["slots"]}
                    for dec in slot_decisions:
                        if not isinstance(dec, dict):
                            continue
                        sid = str(dec.get("slot_id") or "").strip()
                        if sid not in valid_sids:
                            continue
                        m3_e = "vlm_api" if str(dec.get("m3_engine") or "").strip().lower() == "vlm_api" else "yolo"
                        m4_e = "vlm_api" if str(dec.get("m4_engine") or "").strip().lower() == "vlm_api" else "skip"
                        reason = str(dec.get("reason") or ("建议 API 补标" if m3_e == "vlm_api" else "本地 YOLO 已够用")).strip()[:100]
                        conf = dec.get("confidence")
                        if m3_e == "vlm_api":
                            api_recommended += 1
                        if pace_seconds > 0:
                            time.sleep(pace_seconds)
                        self.routing_select_slot({
                            "batch_id": active["batch_id"],
                            "cluster_id": cid,
                            "slot_id": sid,
                            "m3_engine": m3_e,
                            "m4_engine": m4_e,
                            "ai_reason": reason,
                            "ai_confidence": conf,
                            "actor": "ai",
                            "message": f"AI 选中 {cl['label']}·{sid} → {'M3 API' if m3_e == 'vlm_api' else '保留本地 YOLO'}（{reason}）",
                        }, source="ai")
                except Exception as exc:
                    with self._lock:
                        self.routing_job["errors"].append(f"{cid}: {exc}")

                with self._lock:
                    self.routing_job["done"] = idx + 1
                    self.routing_job["cost_cny"] = total_cost
                    self.routing_job["logs"].append(f"[{core.now_str()}] 已评估 {cl['label']}（累计评估花费 ¥{total_cost:.4f}）")

            latest = self._load_or_init_plan(active, rec_dir, auto_cluster=False)
            est = (latest or {}).get("estimate") or {}
            fin_msg = (
                f"AI 选区完成：推荐 {api_recommended} 个槽位走 M3 API"
                f"（预计调用 {est.get('m3_api_calls', 0)} 次 · ¥{est.get('est_cost_cny', 0):.4f}），"
                f"确认无误后点击「仅对选中区域执行 API 标框」。"
            )
            with self._lock:
                self.routing_job.update({
                    "running": False,
                    "status": "done",
                    "cost_cny": total_cost,
                    "message": fin_msg,
                })
                self.routing_job["logs"].append(f"[{core.now_str()}] {fin_msg}")
            self.bus.publish({
                "source": "ai",
                "step": "routing_plan",
                "action": "auto_plan_done",
                "status": "ready",
                "batch_id": active["batch_id"],
                "plan": latest,
                "routing_job": self.routing_job_snapshot(),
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
        """Switch 1 执行器：按 routing_plan.json 仅对选中的槽位做增量 M3/M4 API 标框补丁，不碰未选中区域。"""
        active, rec_dir = self._resolve_routing_batch(body.get("batch_id"))
        plan = self._load_or_init_plan(active, rec_dir, auto_cluster=True)
        assert plan is not None

        # 收集所有选中需要调 API 的 (cluster, slot)
        selected_targets = []
        for cl in plan.get("clusters") or []:
            for s in cl.get("slots") or []:
                if s.get("m3_engine") == "vlm_api" or s.get("m4_engine") == "vlm_api":
                    selected_targets.append((cl, s))
        if not selected_targets:
            return {"ok": False, "error": "当前未选中任何需要走 API 标框的区域（全部保持免费本地 YOLO）"}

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

        max_cost = max(0.0, float(body.get("max_cost_cny") or 0.0))
        concurrency = max(1, min(12, int(body.get("concurrency") or core.get_infer_settings(self.batches_root).get("api_concurrency") or 4)))
        m3_mode = str(body.get("m3_mode") or "block_and_num").strip()
        use_grid_m3 = bool(body.get("use_grid", True))

        # 构造页级任务列表：(page_id, cluster, active_slots_for_cluster)
        cluster_tasks: list[tuple[str, dict, list[dict]]] = []
        for cl in plan.get("clusters") or []:
            act_slots = [s for s in (cl.get("slots") or []) if s.get("m3_engine") == "vlm_api" or s.get("m4_engine") == "vlm_api"]
            if not act_slots:
                continue
            for pid in cl.get("page_ids") or []:
                cluster_tasks.append((pid, cl, act_slots))

        with self._lock:
            if self.routing_job.get("running"):
                return {"ok": False, "error": "当前已有蒸馏标框任务运行中"}
            self._routing_cancel.clear()
            self.routing_job = {
                "running": True,
                "kind": "execute",
                "batch_id": active["batch_id"],
                "vlm_profile": vlm_summary,
                "total": len(cluster_tasks),
                "done": 0,
                "succeeded": 0,
                "failed": 0,
                "m3_boxes_added": 0,
                "m4_boxes_added": 0,
                "cost_cny": 0.0,
                "max_cost_cny": max_cost,
                "stopped_by": "",
                "status": "running",
                "message": f"正在对 {len(cluster_tasks)} 页的选中区域执行增量 API 标框...",
                "logs": [f"[{core.now_str()}] 启动 Switch 1 增量 API 标框（锁定模型：{vlm_summary['label']} / {vlm_summary['model']}，{len(cluster_tasks)} 页，并发 {concurrency}）"],
                "errors": [],
            }

        def _run() -> dict:
            results_path = rec_dir / "results.json"
            results = json.loads(results_path.read_text(encoding="utf-8"))
            pages_by_id = {str(p.get("id") or ""): p for p in (results.get("pages") or [])}
            res_lock = threading.Lock()
            stop_flag = threading.Event()

            def _process_page(pid: str, cl: dict, act_slots: list[dict]):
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

                page_cost = 0.0
                m3_added = 0
                m4_added = 0
                try:
                    with Image.open(img_path) as raw_im:
                        im_rgb = raw_im.convert("RGB")
                        pw, ph = im_rgb.size
                        boxes = list(pg.get("boxes") or [])
                        items = list(pg.get("items") or [])
                        items_changed = False
                        p_fills = [b for b in boxes if int(b.get("cls", -1)) == 4 and len(b.get("box") or []) == 4]
                        matched = layout_cluster.match_page_slots(p_fills, pw, ph, cl["slots"])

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

                        for s in act_slots:
                            if stop_flag.is_set() or self._routing_cancel.is_set():
                                break
                            sid = s["slot_id"]
                            fbox_dict = matched.get(sid)
                            if not fbox_dict:
                                continue
                            fx1, fy1, fx2, fy2 = [float(v) for v in fbox_dict["box"]]
                            ix1, iy1 = max(0, int(round(fx1))), max(0, int(round(fy1)))
                            ix2, iy2 = min(pw, int(round(fx2))), min(ph, int(round(fy2)))
                            if ix2 - ix1 < 24 or iy2 - iy1 < 24:
                                continue
                            zone_rect = [float(ix1), float(iy1), float(ix2), float(iy2)]

                            # 1) M3 API 增量替换（仅替换落在此槽位内的 cls=5/6 与对应旧 fill 条目，不动其他槽位！）
                            if s.get("m3_engine") == "vlm_api":
                                z_crop = im_rgb.crop((ix1, iy1, ix2, iy2))
                                m3_res = infer_m3_vlm_on_image(
                                    z_crop,
                                    cfg=cfg,
                                    root=self.root,
                                    m3_mode=m3_mode,
                                    use_grid=use_grid_m3,
                                    offset_x=float(ix1),
                                    offset_y=float(iy1),
                                    transport=transport,
                                )
                                page_cost += float(m3_res.get("cost_cny") or 0.0)
                                new_m3 = m3_res.get("pixel_boxes") or []
                                # 原位删除此槽位旧 M3 框与暂存无题号旧框（保留其它槽位及所有非 M3 框）
                                boxes = [
                                    b for b in boxes
                                    if not (int(b.get("cls", -1)) in (5, 6) and _box_center_in(b["box"], zone_rect))
                                ]
                                if pg.get("_filtered_unmatched_boxes"):
                                    pg["_filtered_unmatched_boxes"] = [
                                        b for b in pg["_filtered_unmatched_boxes"]
                                        if not (len(b.get("box") or []) == 4 and _box_center_in(b["box"], zone_rect))
                                    ]
                                if pg.get("_filtered_unmatched_items"):
                                    pg["_filtered_unmatched_items"] = [
                                        it for it in pg["_filtered_unmatched_items"]
                                        if not (len(it.get("box") or []) == 4 and _box_center_in(it["box"], zone_rect))
                                    ]
                                # 同步清理本槽位旧 YOLO fill 条目，并为新 API 单题框补建占位条目，杜绝 8904 幽灵旧框
                                items = [
                                    it for it in items
                                    if not (
                                        it.get("kind") == "fill"
                                        and isinstance(it.get("box"), list)
                                        and len(it["box"]) == 4
                                        and _box_center_in(it["box"], zone_rect)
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
                                boxes.extend(new_m3)
                                m3_added += len(new_m3)

                            # 2) 可选 M4 API 细框增量补标（基于该槽位当前最新 cls=5 单题框）
                            if s.get("m4_engine") == "vlm_api":
                                cur_q_blocks = [
                                    b for b in boxes
                                    if int(b.get("cls", -1)) == 5 and _box_center_in(b["box"], zone_rect)
                                ]
                                cur_q_blocks.sort(key=lambda b: (round(float(b["box"][1]), 1), round(float(b["box"][0]), 1)))
                                # 清理本槽位内旧 M4 框
                                boxes = [
                                    b for b in boxes
                                    if not (int(b.get("cls", -1)) in (7, 9) and _box_center_in(b["box"], zone_rect))
                                ]
                                for qb in cur_q_blocks:
                                    if stop_flag.is_set() or self._routing_cancel.is_set():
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
                                        root=self.root,
                                        use_grid=False,
                                        offset_x=float(qx1),
                                        offset_y=float(qy1),
                                        transport=transport,
                                    )
                                    page_cost += float(m4_res.get("cost_cny") or 0.0)
                                    new_m4 = m4_res.get("pixel_boxes") or []
                                    boxes.extend(new_m4)
                                    m4_added += len(new_m4)

                    with res_lock:
                        pg["boxes"] = boxes
                        if items_changed:
                            pg["items"] = items
                        page_file = rec_dir / "pages" / f"{pid}.json"
                        if page_file.is_file():
                            try:
                                pf = json.loads(page_file.read_text(encoding="utf-8"))
                                pf["boxes"] = boxes
                                if items_changed:
                                    pf["items"] = items
                                save_json(page_file, pf)
                            except Exception:
                                pass
                        self.routing_job["succeeded"] += 1
                        self.routing_job["m3_boxes_added"] += m3_added
                        self.routing_job["m4_boxes_added"] += m4_added
                        self.routing_job["cost_cny"] = round(self.routing_job["cost_cny"] + page_cost, 6)
                        self.routing_job["done"] += 1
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
                    "routing_job": snap,
                    "message": f"增量 API 标框：{snap['done']}/{snap['total']} 页（M3 +{snap['m3_boxes_added']} · M4 +{snap['m4_boxes_added']} · ¥{snap['cost_cny']:.4f}）",
                })

            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futs = [pool.submit(_process_page, pid, cl, act_slots) for pid, cl, act_slots in cluster_tasks]
                for fut in as_completed(futs):
                    fut.result()
                    if self._routing_cancel.is_set() and not self.routing_job.get("stopped_by"):
                        self.routing_job["stopped_by"] = "cancelled"
                        stop_flag.set()

            # 统一保存更新后的 results.json（同步重算 fill_items / items_with_transcription）与 routing_plan.json
            stats = results.get("stats")
            if isinstance(stats, dict):
                all_items = [it for p in (results.get("pages") or []) for it in (p.get("items") or [])]
                stats["fill_items"] = sum(1 for it in all_items if it.get("kind") == "fill")
                stats["items_with_transcription"] = sum(1 for it in all_items if "transcription" in it and it.get("transcription"))
            save_json(results_path, results)
            exec_summary = {
                "finished_at": datetime.now().isoformat(timespec="seconds"),
                "succeeded": self.routing_job["succeeded"],
                "failed": self.routing_job["failed"],
                "m3_boxes_added": self.routing_job["m3_boxes_added"],
                "m4_boxes_added": self.routing_job["m4_boxes_added"],
                "cost_cny": self.routing_job["cost_cny"],
                "stopped_by": self.routing_job["stopped_by"],
            }
            latest_plan = self._load_or_init_plan(active, rec_dir, auto_cluster=False) or plan
            latest_plan["last_execution"] = exec_summary
            latest_plan["status"] = "done"
            latest_plan["updated_at"] = exec_summary["finished_at"]
            save_json(rec_dir / "routing_plan.json", latest_plan)

            msg = (
                f"增量 API 标框完成：已处理 {exec_summary['succeeded']}/{len(cluster_tasks)} 页，"
                f"新增 M3 伪框 {exec_summary['m3_boxes_added']} 个"
                + (f"、M4 细框 {exec_summary['m4_boxes_added']} 个" if exec_summary["m4_boxes_added"] else "")
                + f"，实花 ¥{exec_summary['cost_cny']:.4f}（未选中区域保持免费本地 YOLO）。"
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
