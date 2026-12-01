# -*- coding: utf-8 -*-
"""工作台 POST AI 助手、UI 指令、流水线调度与训练控制路由模块。"""
from __future__ import annotations

import time
from pathlib import Path

from apps.workbench import agent_providers, core, train_bridge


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
        )
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    if path == "/api/pipeline/stop":
        res = state.stop_pipeline()
        self._send_json(200, res)
        return True

    if path == "/api/pipeline/retry-failed":
        res = state.start_retry_failed(body.get("batch_id"), source=str(body.get("source") or "gui"))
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

    if path == "/api/train/monitor":
        try:
            run_name = str(body.get("run") or state.train_job.get("run") or "").strip()
            res = state.start_service("monitor", extra={"run": run_name})
            self._send_json(200, {**res, "run": run_name})
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    return False
