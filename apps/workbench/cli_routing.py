# -*- coding: utf-8 -*-
"""工作台 CLI `routing` 同构子命令（驱动 Step 3 版面聚类、视图切换、选区路由、AI 自动选区、增量 API 标框与手写识字）。"""
from __future__ import annotations

import time
from pathlib import Path

from apps.workbench import core
from apps.workbench.cli_common import _emit_output, _hub_alive, _hub_request, _hub_url, _poll_hub_pipeline
from engine import layout_cluster

ROOT = Path(__file__).resolve().parents[2]


def _poll_routing_job(hub: str, batch_id: str | None, timeout: float = 30.0) -> tuple[bool, dict]:
    qs = f"?batch_id={batch_id}" if batch_id else ""
    while True:
        ok, code, res = _hub_request(hub, "GET", f"/api/routing/plan{qs}", timeout=timeout)
        if not ok or code != 200 or not isinstance(res, dict):
            return False, {"ok": False, "error": f"轮询蒸馏任务失败（HTTP {code}）"}
        job = res.get("routing_job") or {}
        if not job.get("running"):
            return bool(res.get("ok")), res
        time.sleep(0.8)


def _out(args, command: str, ok: bool, data: dict, t0: float, error: str = "") -> int:
    err_msg = error or ("" if ok else str(data.get("error") or "执行失败"))
    return _emit_output(
        args,
        command=command,
        ok=ok,
        exit_code=0 if ok else 1,
        data=data if isinstance(data, dict) else {"value": data},
        error=err_msg,
        t0=t0,
        text_lines=[data.get("message") or err_msg] if isinstance(data, dict) and (data.get("message") or err_msg) else None,
    )


def cmd_routing(args, t0: float) -> int:
    act = str(getattr(args, "action", "status") or "status").strip().lower()
    batch_id = getattr(args, "batch", None) or None
    hub = _hub_url(args)
    timeout = float(getattr(args, "timeout", 30.0) or 30.0)
    alive = _hub_alive(hub)

    if act == "status":
        if alive:
            qs = f"?batch_id={batch_id}" if batch_id else ""
            ok, code, res = _hub_request(hub, "GET", f"/api/routing/plan{qs}", timeout=timeout)
            return _out(args, "routing.status", bool(ok and code == 200 and res.get("ok")), res, t0)
        active = core.set_active_batch(batch_id) if batch_id else core.get_active_batch()
        if not active:
            return _out(args, "routing.status", False, {"error": "当前无活跃批次"}, t0)
        plan = layout_cluster.build_initial_routing_plan(active["batch_id"], Path(active["recognize_dir"]), root=ROOT, preserve_existing=True)
        return _out(args, "routing.status", True, {"batch_id": active["batch_id"], "plan": plan}, t0)

    if act == "cluster":
        if alive:
            ok, code, res = _hub_request(hub, "POST", "/api/routing/cluster", payload={
                "batch_id": batch_id, "preserve_existing": not getattr(args, "reset", False), "source": "cli",
            }, timeout=timeout)
            return _out(args, "routing.cluster", bool(ok and code == 200 and res.get("ok")), res, t0)
        active = core.set_active_batch(batch_id) if batch_id else core.get_active_batch()
        if not active:
            return _out(args, "routing.cluster", False, {"error": "当前无活跃批次"}, t0)
        plan = layout_cluster.build_initial_routing_plan(
            active["batch_id"], Path(active["recognize_dir"]), root=ROOT, preserve_existing=not getattr(args, "reset", False),
        )
        return _out(args, "routing.cluster", True, {"batch_id": active["batch_id"], "plan": plan}, t0)

    if act == "view":
        if not alive:
            return _out(args, "routing.view", False, {"error": "同步 GUI 视图需要 8888 工作台运行中"}, t0)
        payload = {
            "batch_id": batch_id,
            "cluster_id": getattr(args, "cluster", "") or "",
            "page_id": getattr(args, "page", "") or "",
            "level": getattr(args, "level", "m3") or "m3",
            "highlight_slot": getattr(args, "slot", "") or "",
            "actor": getattr(args, "actor", "ai") or "ai",
            "message": getattr(args, "message", "") or "",
        }
        ok, code, res = _hub_request(hub, "POST", "/api/routing/view", payload=payload, timeout=timeout)
        return _out(args, "routing.view", bool(ok and code == 200 and res.get("ok")), res, t0)

    if act == "select":
        if not alive:
            return _out(args, "routing.select", False, {"error": "设置蒸馏路由建议先启动 8888 工作台以同步映射到 GUI"}, t0)
        payload = {
            "batch_id": batch_id,
            "cluster_id": getattr(args, "cluster", "") or "",
            "slot_id": getattr(args, "slot", "") or "",
            "m3_engine": getattr(args, "m3", None),
            "m4_engine": getattr(args, "m4", None),
            "ai_reason": getattr(args, "reason", None),
            "actor": getattr(args, "actor", "ai") or "ai",
            "message": getattr(args, "message", "") or "",
        }
        ok, code, res = _hub_request(hub, "POST", "/api/routing/select", payload=payload, timeout=timeout)
        return _out(args, "routing.select", bool(ok and code == 200 and res.get("ok")), res, t0)

    if act == "tree":
        if not alive:
            return _out(args, "routing.tree", False, {"error": "更新蒸馏状态树需要 8888 工作台运行中以同步映射到 GUI"}, t0)
        payload = {
            "batch_id": batch_id,
            "cluster_id": getattr(args, "cluster", "") or "",
            "action": getattr(args, "tree_action", "update") or "update",
            "source": "cli",
        }
        imode = getattr(args, "input_mode", "") or ""
        if imode:
            payload["input_mode"] = imode
        st = getattr(args, "stage", "") or ""
        if st:
            node = {}
            eng = getattr(args, "engine", "") or ""
            if eng:
                node["engine"] = eng
            cls_raw = getattr(args, "classes", "") or ""
            if cls_raw:
                node["classes"] = [int(x.strip()) for x in cls_raw.split(",") if x.strip().isdigit()]
            sc = getattr(args, "scope", "") or ""
            if sc:
                node["scope"] = sc
            sl = getattr(args, "slot", "") or ""
            if sl:
                node["slot_ids"] = [x.strip() for x in sl.split(",") if x.strip()]
            payload["tree"] = {st: node}
        ok, code, res = _hub_request(hub, "POST", "/api/routing/tree", payload=payload, timeout=timeout)
        return _out(args, "routing.tree", bool(ok and code == 200 and res.get("ok")), res, t0)

    if act == "probe":
        if not alive:
            return _out(args, "routing.probe", False, {"error": "单图探测需要 8888 工作台运行中"}, t0)
        payload = {
            "batch_id": batch_id,
            "cluster_id": getattr(args, "cluster", "") or "",
            "page_id": getattr(args, "page", "") or "",
            "vlm_profile": getattr(args, "vlm_profile", None),
            "source": "cli",
        }
        ok, code, res = _hub_request(hub, "POST", "/api/routing/probe", payload=payload, timeout=max(timeout, 90.0))
        return _out(args, "routing.probe", bool(ok and code == 200 and res.get("ok")), res, t0)

    if act == "auto-plan":
        if not alive:
            return _out(args, "routing.auto-plan", False, {"error": "AI 自动选区需要 8888 工作台运行中以实时高亮映射到 GUI"}, t0)
        ok, code, res = _hub_request(hub, "POST", "/api/routing/auto-plan", payload={"batch_id": batch_id, "source": "cli", "vlm_profile": getattr(args, "vlm_profile", None)}, timeout=timeout)
        if not ok or code != 200 or not res.get("ok"):
            return _out(args, "routing.auto-plan", False, res, t0)
        if getattr(args, "detach", False):
            return _out(args, "routing.auto-plan", True, res, t0)
        ok_f, final_res = _poll_routing_job(hub, batch_id, timeout=timeout)
        return _out(args, "routing.auto-plan", ok_f, final_res, t0)

    if act == "execute":
        if not alive:
            return _out(args, "routing.execute", False, {"error": "执行增量 API 标框需要 8888 工作台运行中"}, t0)
        payload = {
            "batch_id": batch_id,
            "max_cost_cny": float(getattr(args, "max_cost", 0.0) or 0.0),
            "m3_mode": getattr(args, "m3_mode", "block_and_num") or "block_and_num",
            "vlm_profile": getattr(args, "vlm_profile", None),
            "source": "cli",
        }
        ok, code, res = _hub_request(hub, "POST", "/api/routing/execute", payload=payload, timeout=timeout)
        if not ok or code != 200 or not res.get("ok"):
            return _out(args, "routing.execute", False, res, t0)
        if getattr(args, "detach", False):
            return _out(args, "routing.execute", True, res, t0)
        ok_f, final_res = _poll_routing_job(hub, batch_id, timeout=timeout)
        return _out(args, "routing.execute", ok_f, final_res, t0)

    if act == "filter-unmatched":
        enable_flag = not bool(getattr(args, "off", False))
        if getattr(args, "on", False):
            enable_flag = True
        if alive:
            ok, code, res = _hub_request(hub, "POST", "/api/routing/switches", payload={
                "batch_id": batch_id,
                "filter_unmatched_m3": enable_flag,
                "source": "cli",
            }, timeout=timeout)
            return _out(args, "routing.filter-unmatched", bool(ok and code == 200 and res.get("ok")), res, t0)
        from apps.workbench.server import WorkbenchState
        st = WorkbenchState(root=ROOT, port=0)
        res = st.routing_set_switches({"batch_id": batch_id, "filter_unmatched_m3": enable_flag}, source="cli")
        return _out(args, "routing.filter-unmatched", bool(res.get("ok")), res, t0)

    if act == "transcribe":
        if not alive:
            return _out(args, "routing.transcribe", False, {"error": "执行手写识字 API 需要 8888 工作台运行中"}, t0)
        payload = {
            "batch_id": batch_id,
            "only_missing": bool(getattr(args, "only_missing", False)),
            "vlm_profile": getattr(args, "vlm_profile", None),
            "source": "cli",
        }
        ok, code, res = _hub_request(hub, "POST", "/api/routing/transcribe", payload=payload, timeout=timeout)
        if not ok or code != 200 or not res.get("ok"):
            return _out(args, "routing.transcribe", False, res, t0)
        if getattr(args, "detach", False):
            return _out(args, "routing.transcribe", True, res, t0)
        p_res = _poll_hub_pipeline(hub, quiet=getattr(args, "quiet", False), as_json=getattr(args, "json", False))
        return _out(args, "routing.transcribe", bool(p_res.get("status") == "done"), p_res, t0)

    return _out(args, "routing", False, {"error": f"未知 routing 子命令：{act}"}, t0)
