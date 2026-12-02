# -*- coding: utf-8 -*-
"""工作台 POST AI 助手、UI 指令、流水线调度与训练控制路由模块。"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from apps.workbench import agent_providers, core, train_bridge, updater
from engine.paths import ensure_training_db_layout, resolve_training_db_dir


def handle_post_ops(self, state, path: str, body: dict) -> bool:
    if path == "/api/ai/run":
        res = state.start_ai_helper(body)
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    if path == "/api/ai/stop":
        res = state.stop_ai_helper(str(body.get("chat_id") or ""))
        self._send_json(200, res)
        return True

    if path == "/api/ai/sessions/new":
        sess = state.ai_manager.create_session(
            surface=str(body.get("surface") or "workbench"),
            provider=str(body.get("provider") or "auto"),
            mode=str(body.get("mode") or "yolo"),
            title=str(body.get("title") or ""),
        )
        self._send_json(200, {"ok": True, "session": sess, "sessions": state.ai_manager.list_sessions()})
        return True

    if path == "/api/ai/sessions/delete":
        cid = str(body.get("chat_id") or "").strip()
        res = state.ai_manager.delete_session(cid)
        self._send_json(200, {**res, "sessions": state.ai_manager.list_sessions()})
        return True

    if path == "/api/agents/test":
        prov = str(body.get("provider") or "zcode").strip().lower()
        cfg_now = core.load_config(state.batches_root)
        res = agent_providers.test_agent_provider(prov, cfg_now)
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    if path == "/api/ui-state":
        snap = state.update_ui_state(body)
        self._send_json(200, {"ok": True, "active": {k: v for k, v in snap.items() if k != "_ts"}})
        return True

    if path == "/api/ui/command":
        ev = {
            "source": str(body.get("source") or "ai"),
            "step": "ui_command",
            "action": str(body.get("action") or "focus").strip()[:32],
            "target": str(body.get("target") or "").strip()[:160],
            "view": str(body.get("view") or "").strip()[:32],
            "label": str(body.get("label") or "").strip()[:120],
            "client_id": str(body.get("client_id") or "").strip()[:64],
            "status": "done",
            "message": str(body.get("label") or f"AI 聚焦界面元素 {body.get('target') or body.get('view') or ''}"),
        }
        state.bus.publish(ev)
        self._send_json(200, {"ok": True, "dispatched": ev})
        return True

    if path == "/api/capture":
        res = state.perform_capture(body)
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    if path == "/api/pipeline/run":
        res = state.start_pipeline(
            body.get("batch_id"),
            source=str(body.get("source") or "gui"),
            mode=str(body.get("mode") or "auto"),
            only_missing=bool(body.get("only_missing", False)),
            vlm_profile=body.get("vlm_profile"),
        )
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    if path == "/api/pipeline/stop":
        res = state.stop_pipeline()
        self._send_json(200, res)
        return True

    if path == "/api/pipeline/retry-failed":
        res = state.start_retry_failed(
            body.get("batch_id"),
            source=str(body.get("source") or "gui"),
            vlm_profile=body.get("vlm_profile"),
        )
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    if path == "/api/benchmark/start":
        res = state.start_benchmark(samples=int(body.get("samples") or 4))
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    if path == "/api/service/stop":
        res = state.stop_service(str(body.get("task_id") or ""))
        self._send_json(200, res)
        return True

    if path == "/api/train/sync-batch":
        try:
            res = train_bridge.sync_batch_to_training_data(
                root=state.root,
                batches_root=state.batches_root,
                batch_id=body.get("batch_id"),
            )
            state.bus.publish({"source": "gui", "step": "train", "status": "done", "message": res["message"]})
            self._send_json(200, res)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/train/prepare-m4":
        try:
            res = state.prepare_m4_crops(body)
            self._send_json(200 if res.get("ok") else 400, res)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/train/prelabel/start":
        try:
            res = state.start_prelabel(body)
            self._send_json(200 if res.get("ok") else 400, res)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/train/prelabel/stop":
        res = state.stop_prelabel()
        self._send_json(200, res)
        return True

    if path == "/api/train/strategy-preview":
        res = state.preview_training_strategy(body)
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    if path == "/api/train/start":
        res = state.start_training(body)
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    if path == "/api/train/stop":
        res = state.stop_training()
        self._send_json(200, res)
        return True

    if path == "/api/train/deploy":
        try:
            res = train_bridge.deploy_run(
                task=str(body.get("task") or "").strip(),
                run_name=str(body.get("run") or "").strip(),
                root=state.root,
            )
            state.bus.publish({"source": "gui", "step": "train", "status": "done", "message": res["message"]})
            self._send_json(200, res)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/train/rollback":
        try:
            res = train_bridge.rollback_model(
                task=str(body.get("task") or "").strip(),
                root=state.root,
            )
            state.bus.publish({"source": "gui", "step": "train", "status": "done", "message": res["message"]})
            self._send_json(200, res)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/train/storage/clean":
        try:
            raw_rids = body.get("run_ids")
            if raw_rids is not None and not isinstance(raw_rids, list):
                self._send_json(400, {"ok": False, "error": "run_ids 必须是数组"})
                return True
            tj = state.train_job_snapshot()
            active_runs = {tj["run"]} if (tj.get("running") and tj.get("run")) else set()
            res = train_bridge.clean_training_storage(
                state.root,
                state.batches_root,
                clean_failed_runs=bool(body.get("clean_failed_runs", False)),
                clean_stale_last_pt=bool(body.get("clean_stale_last_pt", False)),
                clean_duplicate_candidates=bool(body.get("clean_duplicate_candidates", False)),
                run_ids=raw_rids,
                active_run_ids=active_runs,
            )
            if res.get("deleted_count"):
                freed_mb = res["freed_bytes"] / (1024 * 1024)
                state.bus.publish({
                    "source": "gui",
                    "step": "train",
                    "status": "done",
                    "message": f"训练空间安全清理完成：删除 {res['deleted_count']} 项，释放 {freed_mb:.2f} MB",
                })
            self._send_json(200, res)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/train/config":
        try:
            patch = {}
            if "training_db_dir" in body:
                patch["training_db_dir"] = str(body["training_db_dir"] or "").strip()
            if "training_db_enabled" in body:
                patch["training_db_enabled"] = bool(body["training_db_enabled"])
            if patch:
                core.save_config(patch, state.batches_root)
            st = core.get_training_db_status(state.root, state.batches_root)
            # 严格遵守改卷模式 0 创建约束：仅在迭代模式且启用回流时，保存目录/显式建库才静默原子初始化子目录
            if (
                st.get("work_mode") == "iteration"
                and st.get("enabled")
                and ("training_db_dir" in patch or bool(body.get("ensure_dirs")))
            ):
                ensure_training_db_layout(
                    resolve_training_db_dir(root_dir=state.root, batches_root=state.batches_root),
                )
                st = core.get_training_db_status(state.root, state.batches_root)
            tj = state.train_job_snapshot()
            active_runs = {tj["run"]} if (tj.get("running") and tj.get("run")) else set()
            storage = train_bridge.get_training_storage(state.root, state.batches_root, active_run_ids=active_runs)
            self._send_json(200, {
                "ok": True,
                **st,
                "is_custom_dir": not bool(st.get("is_default")),
                "training_db_enabled": bool(st.get("enabled", True)),
                "storage": storage,
            })
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/train/monitor":
        try:
            run_name = str(body.get("run") or state.train_job.get("run") or "").strip()
            res = state.start_service("monitor", extra={"run": run_name})
            self._send_json(200, {**res, "run": run_name})
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/update/apply":
        allow_stash = bool(body.get("allow_dirty_stash", False))
        state.bus.publish({"source": str(body.get("source") or "gui"), "step": "update", "status": "running", "message": "正在获取并应用最新版本..."})
        res = updater.apply_update(state.root, allow_dirty_stash=allow_stash)
        if res.get("ok"):
            state.bus.publish({
                "source": str(body.get("source") or "gui"),
                "step": "update",
                "status": "done",
                "updated": bool(res.get("updated")),
                "message": res.get("message") or "更新完成",
            })
        else:
            state.bus.publish({
                "source": str(body.get("source") or "gui"),
                "step": "update",
                "status": "error",
                "message": res.get("error") or "更新失败",
            })
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    if path == "/api/update/restart":
        relaunch_desktop = bool(body.get("relaunch_desktop", False))
        res = updater.spawn_restart_helper(state.root, port=state.port, relaunch_desktop=relaunch_desktop)
        state.bus.publish({"source": "gui", "step": "update", "status": "restarting", "message": "工作台正在重启以应用新版本..."})
        self._send_json(200, res)
        srv = getattr(self, "server", None)

        def _graceful_exit():
            time.sleep(0.55)
            try:
                state.shutdown_all()
            except Exception:
                pass
            try:
                if srv is not None:
                    srv.shutdown()
            except Exception:
                pass
            os._exit(0)

        threading.Thread(target=_graceful_exit, daemon=True, name="workbench-restart").start()
        return True

    return False
