# -*- coding: utf-8 -*-
"""工作台 GET /api/* 路由处理模块。"""
from __future__ import annotations

import json
import os
import queue
import time
import urllib.parse
from pathlib import Path

from apps.workbench import agent_providers, core, train_bridge, updater
from apps.workbench.state_services import _load_pricing_mod, _load_run_log_mod
from engine import exam_schema as exam_schema_mod


def handle_get(self, state, path: str, parsed) -> bool:
    if path == "/api/health":
        self._send_json(200, {"ok": True, "port": state.port, "ts": core.now_str()})
        return True

    if path == "/api/vlm/config":
        if not self._require_host():
            return True
        self._send_json(200, {
            "ok": True,
            **core.get_vlm_settings(state.root),
            "vlm_lock": state.get_vlm_lock_status(),
        })
        return True

    if path == "/api/pricing":
        if not self._require_host():
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        vlm_cfg = core.get_vlm_settings(state.root)
        q_model = str(qs.get("model", [vlm_cfg.get("model") or ""])[0] or "").strip()
        q_prov = str(qs.get("provider", [vlm_cfg.get("provider") or ""])[0] or "").strip()
        pricing_mod = _load_pricing_mod(state.root)
        cache = pricing_mod.load_pricing_cache(state.root) or {}
        matched = pricing_mod.lookup_model_price(q_model, provider=q_prov, root=state.root)
        self._send_json(200, {
            "ok": True,
            "model": q_model,
            "provider": q_prov,
            "price": matched,
            "cache_exists": bool(cache.get("models")),
            "crawled_at": str(cache.get("crawled_at") or ""),
            "model_count": len(cache.get("models") or {}),
            "providers": cache.get("providers") or {},
            "cache_path": str(pricing_mod.default_cache_path(state.root)),
        })
        return True

    if path == "/api/check":
        if not self._require_host():
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        deep = qs.get("deep", ["0"])[0] in ("1", "true", "yes")
        rep = state.run_check(deep=deep)
        self._send_json(200, rep)
        return True

    if path == "/api/update/check":
        if not self._require_host():
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        fetch = qs.get("fetch", ["1"])[0] not in ("0", "false", "no")
        rep = updater.check_for_updates(state.root, fetch=fetch)
        self._send_json(200 if rep.get("ok") else 400, rep)
        return True

    if path == "/api/benchmark/status":
        if not self._require_host():
            return True
        self._send_json(200, {"ok": True, "benchmark_job": state.benchmark_job_snapshot()})
        return True

    if path == "/api/ai/status":
        if not self._require_host():
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        cid = str((qs.get("chat_id") or [""])[0] or "").strip()
        cfg_now = core.load_config(state.batches_root)
        ai_snap = state.ai_manager.snapshot_session(cid) if cid else state.ai_job_snapshot()
        self._send_json(200, {
            "ok": True,
            "ai_job": ai_snap,
            "sessions": state.ai_manager.list_sessions(),
            "zcode": core.find_zcode(cfg_now),
            "agents": agent_providers.detect_all_agents(cfg_now, deep=False),
        })
        return True

    if path == "/api/ai/sessions":
        if not self._require_host():
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        surf = str((qs.get("surface") or [""])[0] or "").strip() or None
        self._send_json(200, {"ok": True, "sessions": state.ai_manager.list_sessions(surface=surf)})
        return True

    if path == "/api/agents":
        if not self._require_host():
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        deep = qs.get("deep", ["0"])[0] in ("1", "true", "yes")
        probe_v = qs.get("probe_version", ["0"])[0] in ("1", "true", "yes")
        cfg_now = core.load_config(state.batches_root)
        self._send_json(200, agent_providers.detect_all_agents(cfg_now, deep=deep, probe_version=probe_v))
        return True

    if path == "/api/ui-state":
        if not self._require_host():
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        cid = str((qs.get("client_id") or [""])[0] or "").strip()
        self._send_json(200, {"ok": True, "active": state.latest_ui_state(cid)})
        return True

    if path == "/api/config/export":
        if not self._require_host():
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        inc_sec = qs.get("include_secrets", ["0"])[0] in ("1", "true", "yes")
        app_cfg = core._load_app_config_module(state.root)
        bundle = app_cfg.export_config_bundle(
            state.root,
            batches_root=state.batches_root,
            include_secrets=inc_sec,
        )
        self._send_json(200, {
            "ok": True,
            "exported_at": core.now_str(),
            **bundle,
        })
        return True

    if path == "/api/machine":
        if not self._require_host():
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        probe_v = qs.get("probe_version", ["0"])[0] in ("1", "true", "yes")
        info = core.collect_machine_info(state.root, state.batches_root, probe_zcode_version=probe_v)
        info["services"] = state.service_snapshot()
        info["pipeline_lease"] = core.read_pipeline_lease(state.batches_root)
        self._send_json(200, {"ok": True, **info})
        return True

    if path == "/api/runs":
        if not self._require_host():
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        bid = str(qs.get("batch_id", [""])[0] or "").strip() or None
        lim = int(qs.get("limit", ["50"])[0] or 50)
        rl = _load_run_log_mod(state.root)
        runs = rl.list_runs(state.batches_root, batch_id=bid, limit=lim)
        self._send_json(200, {"ok": True, "runs": runs, "count": len(runs)})
        return True

    if path.startswith("/api/runs/"):
        if not self._require_host():
            return True
        rid = urllib.parse.unquote(path[len("/api/runs/"):]).strip("/")
        rl = _load_run_log_mod(state.root)
        det = rl.get_run_detail(state.batches_root, rid)
        if not det:
            self._send_json(404, {"ok": False, "error": f"未找到运行记录：{rid}"})
            return True
        self._send_json(200, {"ok": True, **det})
        return True

    if path == "/api/logs":
        if not self._require_host():
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        rl = _load_run_log_mod(state.root)
        res = rl.query_events(
            state.batches_root,
            run_id=str(qs.get("run_id", [""])[0] or ""),
            batch_id=str(qs.get("batch_id", [""])[0] or ""),
            level=str(qs.get("level", [""])[0] or ""),
            event=str(qs.get("event", [""])[0] or ""),
            page_id=str(qs.get("page_id", [""])[0] or ""),
            grid_id=str(qs.get("grid_id", [""])[0] or ""),
            q=str(qs.get("q", [""])[0] or ""),
            limit=int(qs.get("limit", ["200"])[0] or 200),
            offset=int(qs.get("offset", ["0"])[0] or 0),
        )
        self._send_json(200, {"ok": True, **res})
        return True

    if path == "/api/pipeline/errors":
        if not self._require_host():
            return True
        active = core.get_active_batch(state.batches_root)
        log_txt = ""
        log_path = ""
        if active:
            p = Path(active["recognize_dir"]) / "logs" / "errors.log"
            log_path = str(p)
            if p.is_file():
                log_txt = p.read_text(encoding="utf-8", errors="replace")[-12000:]
        self._send_json(200, {"ok": True, "path": log_path, "content": log_txt})
        return True

    if path == "/api/train/overview":
        if not self._require_host():
            return True
        try:
            tj = state.train_job_snapshot()
            active_runs = {tj["run"]} if (tj.get("running") and tj.get("run")) else set()
            data = train_bridge.get_training_overview(state.root, state.batches_root, active_run_ids=active_runs)
            svcs = state.service_snapshot()
            data["train_job"] = tj
            data["prelabel_job"] = state.prelabel_job_snapshot()
            data["monitor_running"] = bool(svcs.get("monitor", {}).get("running"))
            self._send_json(200, data)
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/train/storage":
        if not self._require_host():
            return True
        try:
            tj = state.train_job_snapshot()
            active_runs = {tj["run"]} if (tj.get("running") and tj.get("run")) else set()
            data = train_bridge.get_training_storage(state.root, state.batches_root, active_run_ids=active_runs)
            self._send_json(200, data)
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/train/config":
        if not self._require_host():
            return True
        st = core.get_training_db_status(state.root, state.batches_root)
        self._send_json(200, {
            "ok": True,
            **st,
            "is_custom_dir": not bool(st.get("is_default")),
            "training_db_enabled": bool(st.get("enabled", True)),
        })
        return True

    if path == "/api/training-db":
        if not self._require_host():
            return True
        self._send_json(200, {"ok": True, **core.get_training_db_status(state.root, state.batches_root)})
        return True

    if path == "/api/ingest/thumb":
        if not self._require_host():
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        raw_p = core._clean_path_str(str((qs.get("path") or [""])[0] or ""))
        w = max(80, min(640, int((qs.get("w") or ["260"])[0] or 260)))
        if not raw_p:
            self._send_json(400, {"ok": False, "error": "缺少路径"})
            return True
        try:
            fp = Path(raw_p).expanduser().resolve()
            if not fp.is_file() or fp.suffix.lower() not in core.IMAGE_EXTS:
                self._send_json(404, {"ok": False, "error": "图片不存在或格式不支持"})
                return True
            from io import BytesIO
            from PIL import Image, ImageOps

            with Image.open(fp) as im_raw:
                im = ImageOps.exif_transpose(im_raw).convert("RGB")
                im.thumbnail((w, int(w * 1.45)), Image.Resampling.BILINEAR)
                buf = BytesIO()
                im.save(buf, format="JPEG", quality=78, optimize=False)
                raw_jpg = buf.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(raw_jpg)))
            self.send_header("Cache-Control", "private, max-age=120")
            self.end_headers()
            self.wfile.write(raw_jpg)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"缩略图生成失败：{exc}"})
        return True

    if path == "/api/schema":
        qs = urllib.parse.parse_qs(parsed.query)
        bid = str((qs.get("batch_id") or [""])[0] or "").strip()
        batch = (
            next((b for b in core.list_batches(state.batches_root) if b["batch_id"] == bid), None)
            if bid else core.get_active_batch(state.batches_root)
        )
        if not batch:
            self._send_json(200, {"ok": True, "batch_id": "", "schema": None, "summary": {"configured": False}, "answer_source": None})
            return True
        bdir = core.batch_root_dir(batch)
        sc = exam_schema_mod.load_batch_schema(bdir)
        src_manifest = core.read_json(bdir / "answer_source" / "manifest.json", None)
        self._send_json(200, {
            "ok": True,
            "batch_id": batch["batch_id"],
            "schema": sc,
            "summary": exam_schema_mod.summarize_schema(sc),
            "answer_source": src_manifest,
        })
        return True

    if path in ("/api/grades", "/api/grades.csv"):
        qs = urllib.parse.parse_qs(parsed.query)
        bid = str((qs.get("batch_id") or [""])[0] or "").strip()
        batch = (
            next((b for b in core.list_batches(state.batches_root) if b["batch_id"] == bid), None)
            if bid else core.get_active_batch(state.batches_root)
        )
        if not batch:
            self._send_json(404, {"ok": False, "error": "当前无活跃批次"})
            return True
        rec_dir = Path(batch["recognize_dir"])
        res_path = rec_dir / "results.json"
        if not res_path.is_file():
            self._send_json(404, {"ok": False, "error": "当前批次尚未完成识别"})
            return True
        results = core.read_json(res_path, {}) or {}
        fb = core.read_json(rec_dir / "feedback.json", {}) or {}
        sc = exam_schema_mod.load_batch_schema(core.batch_root_dir(batch))
        if path == "/api/grades.csv":
            csv_bytes = exam_schema_mod.export_scores_csv(results, fb, sc).encode("utf-8")
            fname = urllib.parse.quote(f"{batch['batch_id']}_成绩单.csv")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{fname}")
            self.send_header("Content-Length", str(len(csv_bytes)))
            self.end_headers()
            self.wfile.write(csv_bytes)
            return True
        graded = exam_schema_mod.grade_batch(results, fb, sc)
        self._send_json(200, {"ok": True, "batch_id": batch["batch_id"], **graded})
        return True

    if path == "/api/overview":
        services = state.service_snapshot()
        data = core.collect_tasks_and_leaderboard(
            root=state.root,
            batches_root=state.batches_root,
            services=services,
            presence=state.presence,
        )
        lan_ip = core.detect_lan_ip()
        lan_url = f"http://{lan_ip}:{state.port}"
        active = data.get("active_batch")
        rec_summary = state._read_run_stats(Path(active["recognize_dir"])) if active else None
        routing_plan_snap = None
        if active and self._is_host():
            rp_path = Path(active["recognize_dir"]) / "routing_plan.json"
            if rp_path.is_file():
                routing_plan_snap = core.read_json(rp_path, None)
        diag_mod = core._load_diag_module(state.root)
        active_schema = exam_schema_mod.load_batch_schema(core.batch_root_dir(active)) if active else None
        cfg_cur = core.load_config(state.batches_root) if self._is_host() else {}
        agents_snap = None
        hw_snap = {}
        if self._is_host():
            now_ts = time.time()
            if state._agents_cache and (now_ts - state._agents_cache[0]) < 15.0:
                agents_snap = state._agents_cache[1]
            else:
                agents_snap = agent_providers.detect_all_agents(cfg_cur, deep=False)
                state._agents_cache = (now_ts, agents_snap)
            if state._hw_cache is None:
                state._hw_cache = diag_mod.probe_compute_hardware()
            hw_snap = state._hw_cache
        data.update({
            "is_host": self._is_host(),
            "default_user_name": __import__("engine.lan_collab", fromlist=["resolve_default_user_name"]).resolve_default_user_name((self.client_address or ("", 0))[0]),
            "lan_ip": lan_ip,
            "lan_url": lan_url,
            "port": state.port,
            "subjects": core.DEFAULT_SUBJECTS,
            "work_mode": core.get_work_mode(state.batches_root),
            "mode_transition": str(cfg_cur.get("mode_transition") or "wave_flip"),
            "training_db": core.get_training_db_status(state.root, state.batches_root) if self._is_host() else None,
            "schema_summary": exam_schema_mod.summarize_schema(active_schema),
            "last_memory_plan": state.last_memory_plan if self._is_host() else None,
            "pipeline_job": state.pipeline_job_snapshot(),
            "recognition_summary": rec_summary,
            "routing_plan": routing_plan_snap,
            "routing_job": state.routing_job_snapshot() if self._is_host() else None,
            "benchmark_job": state.benchmark_job_snapshot() if self._is_host() else None,
            "ai_job": state.ai_job_snapshot() if self._is_host() else None,
            "ai_sessions": state.ai_manager.list_sessions() if self._is_host() else None,
            "zcode": core.find_zcode(cfg_cur) if self._is_host() else None,
            "agents": agents_snap,
            "pipeline_lease": core.read_pipeline_lease(state.batches_root) if self._is_host() else None,
            "infer_settings": core.get_infer_settings(state.batches_root) if self._is_host() else {},
            "hardware": hw_snap,
            "vlm": core.get_vlm_settings(state.root) if self._is_host() else None,
            "vlm_lock": state.get_vlm_lock_status() if self._is_host() else None,
            "last_check": state.last_check if self._is_host() else None,
            "config": cfg_cur,
        })
        self._send_json(200, data)
        return True

    if path == "/api/events":
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        q = state.bus.subscribe()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while not state._stop_event.is_set():
                try:
                    ev = q.get(timeout=5)
                    chunk = ("data: " + json.dumps(ev, ensure_ascii=False) + "\n\n").encode("utf-8")
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            state.bus.unsubscribe(q)
        return True

    return False
