# -*- coding: utf-8 -*-
"""统一工作台 CLI 核心运维与流水线命令（check/status/doctor/ingest/run/retry/stop/benchmark/runs/logs/open）。"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.workbench import agent_providers, core, server as wb_serve  # noqa: E402
from apps.workbench.cli_common import (  # noqa: E402
    _emit_output,
    _hub_alive,
    _hub_request,
    _hub_url,
    _poll_hub_pipeline,
)
from engine import run_log  # noqa: E402

def cmd_check(args, t0: float) -> int:
    hub = _hub_url(args)
    core.emit_event("check", "running", "CLI 正在执行环境自检...", hub_url=hub)
    rep = core.check_environment(ROOT, deep=bool(getattr(args, "deep", False)))
    # 回写到在线工作台 Hub，使 GUI last_check 实时同步（R5）
    synced = False
    if _hub_alive(hub):
        ok_s, _, _ = _hub_request(hub, "POST", "/api/check/sync", {"report": rep, "source": "cli"}, timeout=min(10.0, args.timeout))
        synced = ok_s
    if not synced:
        msg = "环境自检全部通过" if rep["ok"] else f"发现 {rep['error_count']} 项异常"
        core.emit_event("check", "done" if rep["ok"] else "error", msg, {"error_count": rep["error_count"]}, hub_url=hub)

    err_cnt = rep["error_count"]
    summary = "全部通过" if rep["ok"] else f"存在 {err_cnt} 项问题"
    lines = [f"环境自检完成（{rep['elapsed_ms']} ms）— {summary}"]
    for it in rep["items"]:
        icon = "[OK]  " if it["severity"] == "ok" else ("[WARN]" if it["severity"] == "warn" else "[ERR] ")
        lines.append(f"  {icon} {it['name']}: {it['detail']}")
    return _emit_output(
        args,
        command="check",
        ok=bool(rep["ok"]),
        exit_code=0 if rep["ok"] else 1,
        data={**rep, "hub_synced": synced},
        error="" if rep["ok"] else f"环境自检发现 {rep['error_count']} 项异常",
        t0=t0,
        text_lines=lines,
    )


def cmd_status(args, t0: float) -> int:
    hub = _hub_url(args)
    from_hub = False
    if _hub_alive(hub):
        ok_h, _, ov = _hub_request(hub, "GET", "/api/overview", timeout=min(10.0, args.timeout))
        if ok_h and isinstance(ov, dict) and "tasks" in ov:
            data = ov
            from_hub = True
        else:
            data = core.collect_tasks_and_leaderboard(root=ROOT)
    else:
        data = core.collect_tasks_and_leaderboard(root=ROOT)
    core.emit_event("overview", "done", "CLI 查询了当前总览进度", hub_url=hub)
    data = {**data, "from_hub": from_hub}

    ab = data.get("active_batch")
    lines = [f"当前活跃批次：{ab['batch_id'] if ab else '无（尚未导入）'}"]
    for t in data.get("tasks") or []:
        run_tag = " [运行中]" if t.get("running") else ""
        lines.append(f"  - {t['name']}{run_tag}: {t['done']}/{t['total']} {t['unit']}（剩余 {t['remaining']}） | {t['extra']}")
    if data.get("online_users"):
        lines.append("在线成员：" + ", ".join(str(u.get("name") or "") for u in data["online_users"]))
    if data.get("leaderboard"):
        lines.append("人员审阅统计：")
        for p in data["leaderboard"]:
            lines.append(f"  - {p['name']}: {p['count']}")
    return _emit_output(args, command="status", ok=True, exit_code=0, data=data, t0=t0, text_lines=lines)


def cmd_doctor(args, t0: float) -> int:
    hub = _hub_url(args)
    probe_v = bool(getattr(args, "probe_zcode", False))
    info = core.collect_machine_info(ROOT, probe_zcode_version=probe_v)
    hub_up = _hub_alive(hub)
    info["hub"] = {"url": hub, "reachable": hub_up}
    info["pipeline_lease"] = core.read_pipeline_lease()
    if hub_up:
        ok_m, _, m_data = _hub_request(hub, "GET", "/api/machine", timeout=min(10.0, args.timeout))
        if ok_m and isinstance(m_data, dict):
            info["services"] = m_data.get("services") or {}
    lines = [
        f"主机：{info['host']} | OS：{info['os']}",
        f"Python：{info['python']['version']} ({info['python']['executable']})",
        f"设备：{info['hardware'].get('recommended_label')}",
        f"ZCode：{'可用 ' + info['tools']['zcode'].get('cli', '') if info['tools']['zcode'].get('available') else '未检测到'}",
        f"工作台 Hub ({hub})：{'在线' if hub_up else '未运行'}",
        f"视觉模型：{info['vlm'].get('provider')} / {info['vlm'].get('model')} ({info['vlm'].get('api_key_masked') or '未配置'})",
    ]
    return _emit_output(args, command="doctor", ok=True, exit_code=0, data=info, t0=t0, text_lines=lines)


def cmd_capabilities(args, t0: float) -> int:
    hub = _hub_url(args)
    info = core.collect_machine_info(ROOT)
    caps = {
        "cli_entry": "python -m apps.workbench",
        "hub_url": hub,
        "hub_reachable": _hub_alive(hub),
        "global_flags": ["--hub <url>", "--json", "--quiet", "--no-color", "--timeout <sec>"],
        "commands": [
            {"name": "serve", "safety": "service", "args": ["--port", "--open"], "desc": "启动工作台 Web 控制中心"},
            {"name": "check", "safety": "read_only", "args": ["--deep", "--json"], "desc": "检查环境、依赖、权重与 API，并同步至 Hub"},
            {"name": "status", "safety": "read_only", "args": ["--json"], "desc": "查看当前批次、审阅进度、子服务与在线成员"},
            {"name": "doctor", "safety": "read_only", "args": ["--probe-zcode", "--json"], "desc": "返回主机 OS/CPU/GPU/Python/ZCode/端口/路径"},
            {"name": "capabilities", "safety": "read_only", "args": ["--json"], "desc": "输出全量 CLI 能力清单与安全级别"},
            {"name": "vlm-test", "safety": "read_only", "args": ["--json"], "desc": "带 64x64 图测试视觉大模型 API 连通性"},
            {"name": "runs", "safety": "read_only", "args": ["list|show <run_id>", "--batch", "--limit", "--json"], "desc": "查询历史识别与补跑 run 记录"},
            {"name": "logs", "safety": "read_only", "args": ["--run", "--batch", "--level", "--event", "--page", "--grid", "-q", "--limit", "--json"], "desc": "按条件查询统一事件日志"},
            {"name": "agent-prompt", "safety": "read_only", "args": ["--mode plan|guarded", "--note", "--launch", "--json"], "desc": "生成脱敏诊断提示词与 ZCode 调用命令"},
            {"name": "open", "safety": "service", "args": ["<review|annotate|choice|monitor>", "--m", "--no-browser", "--json"], "desc": "拉起并打开子服务"},
            {"name": "ingest", "safety": "mutating", "args": ["--source", "--subject", "--name", "--dry-run", "--json"], "desc": "非破坏性导入并去重命名新试卷"},
            {"name": "run", "safety": "long_task", "args": ["--batch", "--vlm-profile", "--detach", "--json"], "desc": "通过 Hub（或共享租约）执行自动识别"},
            {"name": "retry", "safety": "long_task", "args": ["--batch", "--concurrency", "--vlm-profile", "--detach", "--json"], "desc": "仅补跑失败/结构异常题块（自动单题降级）"},
            {"name": "stop", "safety": "mutating", "args": ["--json"], "desc": "停止工作台正在运行的识别/补跑任务"},
            {"name": "benchmark", "safety": "long_task", "args": ["--samples", "--detach", "--json"], "desc": "执行零 API 费用本机性能压测"},
            {"name": "repair-pip", "safety": "mutating", "args": ["[packages...]", "--dry-run", "--json"], "desc": "测速选源安装缺失 Python 依赖"},
            {"name": "config", "safety": "mutating", "args": ["get|set|profiles|set-vlm|select-vlm|delete-vlm|import|export", "--json"], "desc": "查看/修改统一 config.json 配置与多 VLM 档案，或整包导入导出配置"},
            {"name": "weights", "safety": "mutating", "args": ["status|unpack|clean", "--password <pwd>", "--delete-archive", "--json"], "desc": "查看、校验解压或可选清理根目录权重压缩包 (.7z/.zip)"},
            {"name": "agents", "safety": "read_only", "args": ["list|test", "--deep", "--probe-version", "--json"], "desc": "探测或测试本机可用 CLI Agent（ZCode/OpenCode/CodeBuddy/豆包/Antigravity）"},
            {"name": "capture", "safety": "read_only", "args": ["--target workbench|review", "--mode auto|ui|canvas", "--page", "--item", "--view", "--work-mode", "--dialog", "--expand-arch", "--full-page", "--selector", "--crop", "--with-elements", "--som", "--json"], "desc": "后台离屏无遮挡截图并导出交互元素清单（支持只读视图/模式/弹窗覆盖）"},
            {"name": "ui", "safety": "mutating", "args": ["state|focus|navigate|click", "--target workbench|review", "--selector", "--page", "--item", "--view", "--json"], "desc": "查询前台 UI 焦点或向浏览器投送高亮焦点/跳转指令"},
            {"name": "review", "safety": "mutating", "args": ["status|page|set-text|set-choice|delete-box|re-ocr|confirm|nav", "--review-url", "--json"], "desc": "8904 审阅页同构 CRUD 操作（页级锁防竞争冒险并实时推给前端）"},
            {"name": "train", "safety": "long_task", "args": ["plan|start|storage|clean", "--task m1|m2|m3|m4|choice", "--train-mode finetune|coco_retrain", "--failed-runs", "--stale-last-pt", "--duplicate-candidates", "--run", "--detach", "--json"], "desc": "预览/启动模型双模训练，或统计/一键安全清理训练空间"},
            {"name": "update", "safety": "mutating", "args": ["check|apply", "--no-fetch", "--stash", "--json"], "desc": "检查并一键获取 GitHub 最新版本（Git 快进 / ZIP 安全增量双通道，保护本地数据）"},
        ],
        "agents": agent_providers.detect_all_agents(core.load_config(), deep=False),
        "tools": info["tools"],
        "ports": info["ports"],
        "project_root": info["project_root"],
    }
    lines = [f"工作台 CLI 能力清单（共 {len(caps['commands'])} 条命令，Hub: {'在线' if caps['hub_reachable'] else '未运行'}）"]
    for c in caps["commands"]:
        lines.append(f"  - {c['name']:13s} [{c['safety']:9s}] {c['desc']}")
    return _emit_output(args, command="capabilities", ok=True, exit_code=0, data=caps, t0=t0, text_lines=lines)


def cmd_vlm_test(args, t0: float) -> int:
    hub = _hub_url(args)
    vlm_pid = str(getattr(args, "vlm_profile", "") or "").strip()
    if _hub_alive(hub):
        ok_h, _, res = _hub_request(hub, "POST", "/api/vlm/test", {"profile_id": vlm_pid}, timeout=max(25.0, args.timeout))
        res_ok = bool(ok_h and res.get("ok"))
    else:
        res = core.test_vlm_settings(root=ROOT, profile_id=vlm_pid)
        res_ok = bool(res.get("ok"))
    lines = [
        f"视觉 API 连通性测试：{'通过' if res_ok else '失败'}",
        f"  模型：{res.get('returned_model') or res.get('requested_model') or '-'} | 延迟：{res.get('latency_ms', '-')} ms | 回复：{res.get('reply') or res.get('error') or ''}",
    ]
    return _emit_output(args, command="vlm-test", ok=res_ok, exit_code=0 if res_ok else 1, data=res, error="" if res_ok else str(res.get("error") or "连通性测试失败"), t0=t0, text_lines=lines)


def cmd_repair_pip(args, t0: float) -> int:
    hub = _hub_url(args)
    rep = core.check_environment(ROOT)
    pkgs = args.packages or rep["missing_packages"]
    if not pkgs:
        return _emit_output(args, command="repair-pip", ok=True, exit_code=0, data={"installed": [], "missing": []}, t0=t0, text_lines=["没有缺失的 Python 依赖包。"])
    if getattr(args, "dry_run", False):
        return _emit_output(args, command="repair-pip", ok=True, exit_code=0, data={"dry_run": True, "packages": pkgs}, t0=t0, text_lines=[f"[dry-run] 将测速选源并安装：{', '.join(pkgs)}"])
    core.emit_event("repair_pip", "running", f"CLI 测速选源安装：{', '.join(pkgs)}", hub_url=hub)
    res = core.install_packages(
        pkgs,
        progress_cb=lambda m: (
            (None if (args.json or args.quiet) else print(m, flush=True)),
            core.emit_event("repair_pip", "running", m, hub_url=hub),
        ),
    )
    core.emit_event("repair_pip", "done" if res["ok"] else "error", "依赖安装完成" if res["ok"] else "依赖安装失败", hub_url=hub)
    ok = bool(res.get("ok"))
    return _emit_output(
        args,
        command="repair-pip",
        ok=ok,
        exit_code=0 if ok else 1,
        data=res,
        error="" if ok else (res.get("stderr") or res.get("stdout") or "依赖安装失败")[-400:],
        t0=t0,
        text_lines=["依赖安装完成。"] if ok else [(res.get("stderr") or res.get("stdout") or "依赖安装失败")[-1200:]],
    )


def cmd_agent_prompt(args, t0: float) -> int:
    hub = _hub_url(args)
    cfg = core.load_config()
    rep = None
    if _hub_alive(hub):
        ok_o, _, ov = _hub_request(hub, "GET", "/api/overview", timeout=5.0)
        if ok_o and isinstance(ov.get("last_check"), dict):
            rep = ov["last_check"]
    if rep is None:
        rep = core.check_environment(ROOT)
    prompt = core.build_agent_prompt(rep, root=ROOT, extra_note=args.note or "")
    mode = getattr(args, "mode", "plan") or "plan"
    zc_spec = core.build_zcode_command(prompt, ROOT, mode=mode, cfg=cfg)
    data = {
        "prompt": prompt,
        "mode": mode,
        "zcode": zc_spec.get("zcode") or core.find_zcode(cfg),
        "zcode_command": zc_spec.get("cmd") if zc_spec.get("ok") else None,
        "zcode_env_patch": zc_spec.get("env_patch") if zc_spec.get("ok") else {},
        "opencode_path": core.find_opencode(cfg) or "",
        "cwd": str(ROOT.resolve()),
    }
    if args.launch:
        if _hub_alive(hub) and zc_spec.get("ok"):
            ok_l, _, res = _hub_request(hub, "POST", "/api/ai/run", {"prompt": prompt, "mode": mode}, timeout=10.0)
            data["launch_result"] = res
            return _emit_output(args, command="agent-prompt", ok=ok_l and bool(res.get("ok")), exit_code=0 if (ok_l and res.get("ok")) else 1, data=data, error="" if res.get("ok") else str(res.get("error") or ""), t0=t0, text_lines=[str(res.get("message") or res.get("error") or "")])
        res = core.launch_opencode(ROOT, prompt)
        core.emit_event("agent", "done", res["message"], hub_url=hub)
        data["launch_result"] = res
        return _emit_output(args, command="agent-prompt", ok=True, exit_code=0, data=data, t0=t0, text_lines=[res["message"]])

    copied = False if args.json else core.copy_to_clipboard(prompt)
    data["copied"] = copied
    lines = [prompt]
    if copied:
        lines.append("\n（已同步复制到系统剪贴板）")
    return _emit_output(args, command="agent-prompt", ok=True, exit_code=0, data=data, t0=t0, text_lines=lines)


def cmd_ingest(args, t0: float) -> int:
    hub = _hub_url(args)
    src = Path(args.source).expanduser().resolve()
    if getattr(args, "dry_run", False):
        if not src.is_dir():
            return _emit_output(args, command="ingest", ok=False, exit_code=1, data={}, error=f"找不到源文件夹：{src}", t0=t0)
        files = sorted(p for p in src.rglob("*") if p.is_file() and p.suffix.lower() in core.IMAGE_EXTS)
        data = {"dry_run": True, "source": str(src), "subject": args.subject, "batch_name": args.name, "image_count": len(files)}
        return _emit_output(args, command="ingest", ok=True, exit_code=0, data=data, t0=t0, text_lines=[f"[dry-run] 发现 {len(files)} 张图片（来源：{src}，学科：{args.subject}）"])

    if _hub_alive(hub):
        ok_h, _, res = _hub_request(
            hub,
            "POST",
            "/api/ingest",
            {"source_dir": str(src), "subject": args.subject, "batch_name": args.name or ""},
            timeout=max(120.0, args.timeout),
        )
        if ok_h and res.get("ok"):
            meta = res.get("batch") or {}
            return _emit_output(args, command="ingest", ok=True, exit_code=0, data=meta, t0=t0, text_lines=[res.get("message") or "", f"  图片目录：{meta.get('images_dir', '')}"])
        return _emit_output(args, command="ingest", ok=False, exit_code=1, data=res, error=str(res.get("error") or "入库失败"), t0=t0)

    core.emit_event("ingest", "running", f"CLI 正在整理入库（学科：{args.subject}）...", hub_url=hub)
    try:
        meta = core.ingest_batch(
            source_dir=args.source,
            subject=args.subject,
            batch_name=args.name,
            progress_cb=lambda m: (
                (None if (args.json or args.quiet) else print(m, flush=True)),
                core.emit_event("ingest", "running", m, hub_url=hub),
            ),
        )
    except Exception as exc:
        return _emit_output(args, command="ingest", ok=False, exit_code=1, data={}, error=str(exc), t0=t0)
    msg = f"入库完成：{meta['batch_id']}（新增 {meta['last_imported']} 张，跳过重复 {meta['last_skipped_dup']} 张）"
    core.emit_event("ingest", "done", msg, {"batch_id": meta["batch_id"]}, hub_url=hub)
    return _emit_output(args, command="ingest", ok=True, exit_code=0, data=meta, t0=t0, text_lines=[msg, f"  图片目录：{meta['images_dir']}"])


def cmd_run(args, t0: float) -> int:
    hub = _hub_url(args)
    vlm_pid = getattr(args, "vlm_profile", None) or None
    if _hub_alive(hub):
        ok_h, _, res = _hub_request(hub, "POST", "/api/pipeline/run", {"batch_id": args.batch, "source": "cli", "vlm_profile": vlm_pid}, timeout=max(20.0, args.timeout))
        if not ok_h or not res.get("ok"):
            return _emit_output(args, command="run", ok=False, exit_code=1, data=res, error=str(res.get("error") or "工作台拒绝启动识别"), t0=t0)
        if getattr(args, "detach", False):
            return _emit_output(args, command="run", ok=True, exit_code=0, data={**res, "via_hub": True, "detached": True}, t0=t0, text_lines=[f"已通过工作台启动自动识别：{res.get('batch_id')}（后台运行）"])
        done_ok, rc, pj = _poll_hub_pipeline(hub, quiet=bool(args.json or args.quiet))
        return _emit_output(args, command="run", ok=done_ok, exit_code=rc, data={"via_hub": True, "batch_id": res.get("batch_id"), "pipeline_job": pj}, error="" if done_ok else str((pj.get("error_report") or {}).get("reason") or pj.get("status") or ""), t0=t0)

    # 工作台未运行时：获取跨进程任务租约，防止并发撞车
    active = core.set_active_batch(args.batch) if args.batch else core.get_active_batch()
    if not active:
        return _emit_output(args, command="run", ok=False, exit_code=1, data={}, error="尚未导入任何批次，请先运行 ingest 导入试卷", t0=t0)
    app_cfg = core._load_app_config_module(ROOT)
    try:
        frozen_vlm = app_cfg.resolve_vlm_profile(ROOT, profile_id=vlm_pid, respect_env=True)
    except ValueError as exc:
        return _emit_output(args, command="run", ok=False, exit_code=1, data={}, error=str(exc), t0=t0)
    lease = core.acquire_pipeline_lease("recognize", active["batch_id"], owner="cli")
    if not lease.get("ok"):
        return _emit_output(args, command="run", ok=False, exit_code=1, data=lease, error=str(lease.get("error") or "已有任务运行中"), t0=t0)
    token = lease["lease"]["token"]
    try:
        infer_cfg = core.get_infer_settings()
        cmd = [
            sys.executable, "-B", str(ROOT / "engine" / "run.py"), "--recognize",
            "--input", active.get("source_manifest") or active["images_dir"],
            "--out", active["recognize_dir"],
            "--device", str(infer_cfg["infer_device"]),
            "--yolo-batch", str(infer_cfg["yolo_batch"]),
            "--workers", str(infer_cfg["cpu_workers"]),
            "--concurrency", str(infer_cfg["api_concurrency"]),
        ]
        if vlm_pid:
            cmd += ["--vlm-profile", str(vlm_pid)]
        proc = subprocess.run(cmd, cwd=str(ROOT), env=app_cfg.freeze_vlm_env(frozen_vlm), capture_output=bool(args.json or args.quiet), text=True, encoding="utf-8", errors="replace")
        ok = proc.returncode == 0
        return _emit_output(args, command="run", ok=ok, exit_code=proc.returncode, data={"via_hub": False, "batch_id": active["batch_id"], "returncode": proc.returncode}, error="" if ok else f"自动识别异常退出 ({proc.returncode})", t0=t0)
    finally:
        core.release_pipeline_lease(token)


def cmd_retry(args, t0: float) -> int:
    hub = _hub_url(args)
    vlm_pid = getattr(args, "vlm_profile", None) or None
    if _hub_alive(hub):
        ok_h, _, res = _hub_request(hub, "POST", "/api/pipeline/retry-failed", {"batch_id": args.batch, "source": "cli", "vlm_profile": vlm_pid}, timeout=max(20.0, args.timeout))
        if not ok_h or not res.get("ok"):
            return _emit_output(args, command="retry", ok=False, exit_code=1, data=res, error=str(res.get("error") or "工作台拒绝启动补跑"), t0=t0)
        if getattr(args, "detach", False):
            return _emit_output(args, command="retry", ok=True, exit_code=0, data={**res, "via_hub": True, "detached": True}, t0=t0, text_lines=[f"已通过工作台启动失败图块补跑：{res.get('batch_id')}（后台运行）"])
        done_ok, rc, pj = _poll_hub_pipeline(hub, quiet=bool(args.json or args.quiet))
        return _emit_output(args, command="retry", ok=done_ok, exit_code=rc, data={"via_hub": True, "batch_id": res.get("batch_id"), "pipeline_job": pj}, error="" if done_ok else str(pj.get("status") or ""), t0=t0)

    active = core.set_active_batch(args.batch) if args.batch else core.get_active_batch()
    if not active:
        return _emit_output(args, command="retry", ok=False, exit_code=1, data={}, error="还没有导入批次", t0=t0)
    lease = core.acquire_pipeline_lease("retry", active["batch_id"], owner="cli")
    if not lease.get("ok"):
        return _emit_output(args, command="retry", ok=False, exit_code=1, data=lease, error=str(lease.get("error") or "已有任务运行中"), t0=t0)
    token = lease["lease"]["token"]
    try:
        from scripts.retry_failed_tiles import retry_failed_grids
        infer_cfg = core.get_infer_settings()
        conc = int(getattr(args, "concurrency", None) or infer_cfg["api_concurrency"])
        res = retry_failed_grids(
            Path(active["recognize_dir"]),
            concurrency=conc,
            progress_cb=(None if (args.json or args.quiet) else (lambda m: print(m, flush=True))),
            actor="cli",
            vlm_profile=vlm_pid,
        )
        ok = bool(res.get("ok"))
        return _emit_output(args, command="retry", ok=ok, exit_code=0 if ok else int(res.get("exit_code") or 1), data={**res, "via_hub": False, "batch_id": active["batch_id"]}, error="" if ok else str(res.get("error") or ""), t0=t0, text_lines=[str(res.get("message") or res.get("error") or "")])
    finally:
        core.release_pipeline_lease(token)


def cmd_stop(args, t0: float) -> int:
    hub = _hub_url(args)
    if not _hub_alive(hub):
        return _emit_output(args, command="stop", ok=False, exit_code=1, data={}, error=f"工作台未运行（{hub}）", t0=t0)
    ok_h, _, res = _hub_request(hub, "POST", "/api/pipeline/stop", {}, timeout=min(10.0, args.timeout))
    return _emit_output(args, command="stop", ok=ok_h and bool(res.get("ok")), exit_code=0 if (ok_h and res.get("ok")) else 1, data=res, error="" if res.get("ok") else str(res.get("error") or ""), t0=t0, text_lines=[str(res.get("message") or "")])


def cmd_benchmark(args, t0: float) -> int:
    hub = _hub_url(args)
    samples = max(2, min(8, int(getattr(args, "samples", 4) or 4)))
    if _hub_alive(hub):
        ok_h, _, res = _hub_request(hub, "POST", "/api/benchmark/start", {"samples": samples}, timeout=min(15.0, args.timeout))
        if not ok_h or not res.get("ok"):
            return _emit_output(args, command="benchmark", ok=False, exit_code=1, data=res, error=str(res.get("error") or "无法启动压测"), t0=t0)
        if getattr(args, "detach", False):
            return _emit_output(args, command="benchmark", ok=True, exit_code=0, data={"via_hub": True, "detached": True}, t0=t0, text_lines=["已通过工作台启动本机性能压测"])
        deadline = time.monotonic() + 300.0
        while time.monotonic() < deadline:
            ok_s, _, st = _hub_request(hub, "GET", "/api/benchmark/status", timeout=5.0)
            bj = (st or {}).get("benchmark_job") or {}
            if ok_s and not bj.get("running"):
                ok_b = bj.get("status") == "done"
                return _emit_output(args, command="benchmark", ok=ok_b, exit_code=0 if ok_b else 1, data={"via_hub": True, "benchmark_job": bj}, error=str(bj.get("error") or ""), t0=t0, text_lines=[str((bj.get("result") or {}).get("summary") or bj.get("error") or "压测结束")])
            time.sleep(0.8)
        return _emit_output(args, command="benchmark", ok=False, exit_code=1, data={}, error="等待压测超时", t0=t0)

    from scripts.benchmark_local import run_benchmark
    res = run_benchmark(ROOT, sample_count=samples, progress_cb=(None if (args.json or args.quiet) else (lambda m: print(m, flush=True))))
    ok = bool(res.get("ok"))
    return _emit_output(args, command="benchmark", ok=ok, exit_code=0 if ok else 1, data={**res, "via_hub": False}, error="" if ok else str(res.get("error") or ""), t0=t0, text_lines=[str(res.get("summary") or res.get("error") or "")])


def cmd_runs(args, t0: float) -> int:
    hub = _hub_url(args)
    action = getattr(args, "action", "list") or "list"
    if action == "show":
        rid = str(getattr(args, "run_id", "") or "").strip()
        if not rid:
            return _emit_output(args, command="runs", ok=False, exit_code=2, data={}, error="show 子命令需要提供 run_id", t0=t0)
        if _hub_alive(hub):
            ok_h, _, det = _hub_request(hub, "GET", f"/api/runs/{urllib.parse.quote(rid)}", timeout=min(10.0, args.timeout))
            if ok_h and det.get("ok"):
                return _emit_output(args, command="runs", ok=True, exit_code=0, data=det, t0=t0, text_lines=[json.dumps(det, ensure_ascii=False, indent=2)])
        det = run_log.get_run_detail(core.DEFAULT_BATCHES_ROOT, rid, batch_id=getattr(args, "batch", None))
        if not det:
            return _emit_output(args, command="runs", ok=False, exit_code=1, data={}, error=f"未找到运行记录：{rid}", t0=t0)
        return _emit_output(args, command="runs", ok=True, exit_code=0, data=det, t0=t0, text_lines=[json.dumps(det, ensure_ascii=False, indent=2)])

    bid = getattr(args, "batch", None)
    lim = int(getattr(args, "limit", 50) or 50)
    runs = None
    if _hub_alive(hub):
        qs = urllib.parse.urlencode({k: v for k, v in [("batch_id", bid), ("limit", lim)] if v})
        ok_h, _, body = _hub_request(hub, "GET", f"/api/runs?{qs}", timeout=min(10.0, args.timeout))
        if ok_h and body.get("ok"):
            runs = body.get("runs") or []
    if runs is None:
        runs = run_log.list_runs(core.DEFAULT_BATCHES_ROOT, batch_id=bid, limit=lim)
    lines = [f"历史运行记录（共 {len(runs)} 条）："]
    for r in runs:
        lines.append(f"  - {r['run_id']} | {r['kind']:9s} | {r['status']:6s} | {r['batch_id']} | {r.get('started_at', '')}")
    return _emit_output(args, command="runs", ok=True, exit_code=0, data={"runs": runs, "count": len(runs)}, t0=t0, text_lines=lines)


def cmd_logs(args, t0: float) -> int:
    hub = _hub_url(args)
    params = {
        "run_id": getattr(args, "run", "") or "",
        "batch_id": getattr(args, "batch", "") or "",
        "level": getattr(args, "level", "") or "",
        "event": getattr(args, "event", "") or "",
        "page_id": getattr(args, "page", "") or "",
        "grid_id": getattr(args, "grid", "") or "",
        "q": getattr(args, "query", "") or "",
        "limit": int(getattr(args, "limit", 100) or 100),
    }
    res = None
    if _hub_alive(hub):
        qs = urllib.parse.urlencode({k: v for k, v in params.items() if v != ""})
        ok_h, _, body = _hub_request(hub, "GET", f"/api/logs?{qs}", timeout=min(10.0, args.timeout))
        if ok_h and body.get("ok"):
            res = body
    if res is None:
        res = run_log.query_events(core.DEFAULT_BATCHES_ROOT, **params)
    items = res.get("items") or []
    lines = [f"事件日志（命中 {res.get('total', len(items))} 条，显示 {len(items)} 条）："]
    for it in items:
        lines.append(f"  [{it.get('ts', '')}] [{it.get('level', 'INFO')}] {it.get('event', '')} | {it.get('message', '')}")
    return _emit_output(args, command="logs", ok=True, exit_code=0, data=res, t0=t0, text_lines=lines)


def cmd_open(args, t0: float) -> int:
    hub = _hub_url(args)
    ok_h, _, res = _hub_request(hub, "POST", "/api/service/ensure", {"task_id": args.task, "m": args.m}, timeout=max(12.0, args.timeout))
    if not ok_h or not res.get("ok"):
        err = res.get("error") or f"工作台未运行或拉起失败（{hub}），请先运行 `python -m apps.workbench serve --open`"
        return _emit_output(args, command="open", ok=False, exit_code=1, data=res, error=str(err), t0=t0)
    url = f"http://127.0.0.1:{res['port']}/"
    if not args.no_browser:
        wb_serve.open_app_window(url)
    return _emit_output(args, command="open", ok=True, exit_code=0, data={**res, "url": url}, t0=t0, text_lines=[f"服务已就绪：{url}"])


def cmd_prelabel(args, t0: float) -> int:
    hub = _hub_url(args)
    payload = {
        "task": args.task,
        "engine": args.engine,
        "prepare_m4": bool(getattr(args, "prepare_m4", False)),
        "limit": int(getattr(args, "limit", 0) or 0),
        "max_cost_cny": float(getattr(args, "max_cost", 0.0) or 0.0),
        "overwrite": bool(getattr(args, "overwrite", False)),
        "m3_mode": getattr(args, "m3_mode", "block_only") or "block_only",
        "vlm_profile": getattr(args, "vlm_profile", None) or None,
    }
    if getattr(args, "detach", False):
        ok_h, _, res = _hub_request(hub, "POST", "/api/train/prelabel/start", payload, timeout=max(10.0, args.timeout))
        if ok_h and res.get("ok"):
            return _emit_output(
                args, command="prelabel", ok=True, exit_code=0,
                data={**res, "via_hub": True, "detached": True}, t0=t0,
                text_lines=[f"已在工作台后台启动 {args.task.upper()} 预标注任务（{res.get('engine')}）"],
            )
        err = res.get("error") or f"工作台 Hub 未运行或启动失败（{hub}）"
        return _emit_output(args, command="prelabel", ok=False, exit_code=1, data=res, error=str(err), t0=t0)

    from training import vlm_prelabel  # noqa: E402
    prep_res = None
    if payload["prepare_m4"] and payload["task"] == "m4":
        prep_res = vlm_prelabel.prepare_m4_crops_from_m3(root=ROOT)
        if not prep_res.get("ok"):
            return _emit_output(args, command="prelabel", ok=False, exit_code=1, data=prep_res, error=str(prep_res.get("error") or "切图失败"), t0=t0)
    res = vlm_prelabel.run_prelabel(
        payload["task"],
        root=ROOT,
        engine=payload["engine"],
        overwrite_pred=payload["overwrite"],
        limit=payload["limit"],
        max_cost_cny=payload["max_cost_cny"],
        m3_mode=payload["m3_mode"],
        vlm_profile=payload["vlm_profile"],
    )
    if prep_res:
        res["prepare_m4"] = prep_res
    ok = bool(res.get("ok"))
    return _emit_output(
        args, command="prelabel", ok=ok, exit_code=0 if ok else 1,
        data=res, error="" if ok else str(res.get("error") or ""), t0=t0,
        text_lines=[str(res.get("message") or res.get("error") or "")],
    )


def cmd_train(args, t0: float) -> int:
    from apps.workbench import train_bridge  # noqa: E402

    hub = _hub_url(args)
    action = str(getattr(args, "action", "plan") or "plan").lower()

    if action == "storage":
        res = None
        if _hub_alive(hub):
            ok_h, _, body = _hub_request(hub, "GET", "/api/train/storage", timeout=min(15.0, args.timeout))
            if ok_h and isinstance(body, dict) and body.get("ok"):
                res = body
        if res is None:
            res = train_bridge.get_training_storage(ROOT)
        mb = lambda b: f"{(int(b or 0) / (1024 * 1024)):.2f} MB"
        bd = res.get("breakdown") or {}
        cl = res.get("cleanable") or {}
        lines = [
            f"训练库目录：{res.get('training_db_dir')}（{'自定义' if res.get('is_custom_dir') else '默认'} · 回流{'开启' if res.get('training_db_enabled') else '关闭'}）",
            f"总占用：{mb(res.get('total_bytes'))}（data {mb((bd.get('data') or {}).get('bytes'))} / train {mb((bd.get('train') or {}).get('bytes'))} / models {mb((bd.get('models') or {}).get('bytes'))}） · 总已审：{res.get('total_reviewed', 0)}",
            f"可安全回收：{mb(cl.get('total_reclaimable_bytes'))}（失败 run {(cl.get('failed_runs') or {}).get('count', 0)} 个、冗余 last.pt {(cl.get('stale_last_pt') or {}).get('count', 0)} 个、重复/孤立候补 {(cl.get('duplicate_candidates') or {}).get('count', 0)} 个）",
        ]
        return _emit_output(args, command="train.storage", ok=True, exit_code=0, data=res, t0=t0, text_lines=lines)

    if action == "clean":
        clean_all = bool(getattr(args, "clean_all", False))
        clean_req = {
            "clean_failed_runs": clean_all or bool(getattr(args, "failed_runs", False)),
            "clean_stale_last_pt": clean_all or bool(getattr(args, "stale_last_pt", False)),
            "clean_duplicate_candidates": clean_all or bool(getattr(args, "duplicate_candidates", False)),
            "run_ids": list(getattr(args, "run_ids", None) or []),
        }
        res = None
        if _hub_alive(hub):
            ok_h, _, body = _hub_request(hub, "POST", "/api/train/storage/clean", clean_req, timeout=max(20.0, args.timeout))
            if isinstance(body, dict) and ("deleted_count" in body or "error" in body):
                res = body
                if not ok_h:
                    return _emit_output(args, command="train.clean", ok=False, exit_code=1, data=res, error=str(res.get("error") or "清理失败"), t0=t0)
        if res is None:
            try:
                res = train_bridge.clean_training_storage(
                    ROOT,
                    clean_failed_runs=clean_req["clean_failed_runs"],
                    clean_stale_last_pt=clean_req["clean_stale_last_pt"],
                    clean_duplicate_candidates=clean_req["clean_duplicate_candidates"],
                    run_ids=clean_req["run_ids"],
                )
            except Exception as exc:
                return _emit_output(args, command="train.clean", ok=False, exit_code=1, data={}, error=str(exc), t0=t0)
        freed_mb = (int(res.get("freed_bytes") or 0)) / (1024 * 1024)
        lines = [
            f"训练空间清理完成：删除 {res.get('deleted_count', 0)} 项，释放 {freed_mb:.2f} MB（跳过 {len(res.get('skipped') or [])} 项）"
        ]
        return _emit_output(args, command="train.clean", ok=bool(res.get("ok")), exit_code=0 if res.get("ok") else 1, data=res, t0=t0, text_lines=lines)

    if not getattr(args, "task", ""):
        return _emit_output(args, command=f"train.{action}", ok=False, exit_code=2, data={}, error="train plan/start 需要指定 --task (m1/m2/m3/m4/choice)", t0=t0)

    payload = {
        "task": args.task,
        "train_mode": getattr(args, "train_mode", "finetune") or "finetune",
        "purpose": getattr(args, "purpose", None),
        "epochs": getattr(args, "epochs", None),
        "imgsz": getattr(args, "imgsz", None),
        "batch": getattr(args, "batch", None),
        "device": getattr(args, "device", None),
        "lr": getattr(args, "lr", None),
        "freeze": getattr(args, "freeze", None),
        "patience": getattr(args, "patience", None),
        "scale": getattr(args, "scale", None),
        "translate": getattr(args, "translate", None),
        "degrees": getattr(args, "degrees", None),
        "fliplr": getattr(args, "fliplr", None),
        "replay_enabled": (False if getattr(args, "no_replay", False) else None),
        "replay_ratio": getattr(args, "replay_ratio", None),
        "replay_max_old": getattr(args, "replay_max_old", None),
        "new_sample_repeat": getattr(args, "new_sample_repeat", None),
        "skip_dual_eval": bool(getattr(args, "skip_dual_eval", False)),
    }
    clean_payload = {k: v for k, v in payload.items() if v is not None}

    if action == "plan":
        if _hub_alive(hub):
            ok_h, _, res = _hub_request(hub, "POST", "/api/train/strategy-preview", clean_payload, timeout=min(15.0, args.timeout))
            if ok_h and isinstance(res, dict) and "strategy" in res:
                strat = res["strategy"]
                lines = [
                    f"训练策略预估 ({args.task.upper()})：{strat.get('summary', '')}",
                    f"  请求模式：{strat.get('requested_train_mode')} -> 生效模式：{strat.get('effective_train_mode')} ({strat.get('regime')})",
                ]
                return _emit_output(args, command="train.plan", ok=True, exit_code=0, data=res, t0=t0, text_lines=lines)
        try:
            res = train_bridge.plan_training_preview(
                args.task,
                root=ROOT,
                train_mode=clean_payload.get("train_mode", "finetune"),
                epochs=payload["epochs"],
                lr=payload["lr"],
                freeze=payload["freeze"],
                patience=payload["patience"],
                scale=payload["scale"],
                translate=payload["translate"],
                degrees=payload["degrees"],
                fliplr=payload["fliplr"],
                replay_enabled=payload["replay_enabled"],
                replay_ratio=payload["replay_ratio"],
                replay_max_old=payload["replay_max_old"],
                new_sample_repeat=payload["new_sample_repeat"],
                device=payload["device"],
                batch=payload["batch"],
                imgsz=payload["imgsz"],
            )
            strat = res["strategy"]
            lines = [
                f"训练策略预估 ({args.task.upper()})：{strat.get('summary', '')}",
                f"  请求模式：{strat.get('requested_train_mode')} -> 生效模式：{strat.get('effective_train_mode')} ({strat.get('regime')})",
            ]
            return _emit_output(args, command="train.plan", ok=True, exit_code=0, data=res, t0=t0, text_lines=lines)
        except Exception as exc:
            return _emit_output(args, command="train.plan", ok=False, exit_code=1, data={}, error=str(exc), t0=t0)

    if getattr(args, "detach", False) or _hub_alive(hub):
        ok_h, _, res = _hub_request(hub, "POST", "/api/train/start", clean_payload, timeout=max(15.0, args.timeout))
        if ok_h and res.get("ok"):
            return _emit_output(
                args, command="train.start", ok=True, exit_code=0,
                data={**res, "via_hub": True, "detached": True}, t0=t0,
                text_lines=[f"已通过工作台启动 {args.task.upper()} 训练：{res.get('run')}（{res.get('effective_train_mode')} / {res.get('regime')}）"],
            )
        if getattr(args, "detach", False):
            err = res.get("error") or f"工作台 Hub 未运行或启动训练失败（{hub}）"
            return _emit_output(args, command="train.start", ok=False, exit_code=1, data=res, error=str(err), t0=t0)

    try:
        res = train_bridge.run_supervised_training(
            task=args.task,
            purpose=payload["purpose"] or ("COCO全量重训" if clean_payload.get("train_mode") == "coco_retrain" else "工作台微调"),
            epochs=payload["epochs"],
            imgsz=payload["imgsz"],
            batch=payload["batch"],
            device=payload["device"],
            lr=payload["lr"],
            train_mode=clean_payload.get("train_mode", "finetune"),
            freeze=payload["freeze"],
            patience=payload["patience"],
            scale=payload["scale"],
            translate=payload["translate"],
            degrees=payload["degrees"],
            fliplr=payload["fliplr"],
            replay_enabled=payload["replay_enabled"],
            replay_ratio=payload["replay_ratio"],
            replay_max_old=payload["replay_max_old"],
            new_sample_repeat=payload["new_sample_repeat"],
            skip_dual_eval=payload["skip_dual_eval"],
        )
        ok = bool(res.get("result", {}).get("success"))
        return _emit_output(
            args, command="train.start", ok=ok, exit_code=0 if ok else 1,
            data={**res, "via_hub": False}, error="" if ok else str(res.get("result", {}).get("error") or "训练失败"),
            t0=t0, text_lines=[f"训练完成：{res.get('run')} (success={ok})"],
        )
    except Exception as exc:
        return _emit_output(args, command="train.start", ok=False, exit_code=1, data={}, error=str(exc), t0=t0)


def cmd_update(args, t0: float) -> int:
    from apps.workbench import updater  # noqa: E402

    hub = _hub_url(args)
    action = str(getattr(args, "action", "check") or "check").lower()
    if action == "check":
        fetch = not bool(getattr(args, "no_fetch", False))
        res = None
        if _hub_alive(hub):
            ok_h, _, body = _hub_request(hub, "GET", f"/api/update/check?fetch={'1' if fetch else '0'}", timeout=max(30.0, args.timeout))
            if isinstance(body, dict) and ("mode" in body or "error" in body):
                res = body
        if res is None:
            res = updater.check_for_updates(ROOT, fetch=fetch)
        ok = bool(res.get("ok"))
        lines = [str(res.get("message") or res.get("error") or "")]
        if ok:
            lines.append(
                f"模式：{res.get('mode')} | 分支：{res.get('branch')} | 本地：{res.get('local_short') or '-'} | 远端：{res.get('remote_short') or '-'}"
            )
            for c in (res.get("commits") or [])[:8]:
                lines.append(f"  - [{c.get('short')}] {c.get('date')} {c.get('subject')}")
        return _emit_output(
            args,
            command="update.check",
            ok=ok,
            exit_code=0 if ok else 1,
            data=res,
            error="" if ok else str(res.get("error") or "检查更新失败"),
            t0=t0,
            text_lines=lines,
        )

    if action == "apply":
        allow_stash = bool(getattr(args, "stash", False))
        res = None
        if _hub_alive(hub):
            _, _, body = _hub_request(
                hub,
                "POST",
                "/api/update/apply",
                {"allow_dirty_stash": allow_stash, "source": "cli"},
                timeout=max(60.0, args.timeout),
            )
            if isinstance(body, dict) and ("mode" in body or "error" in body):
                res = body
        if res is None:
            res = updater.apply_update(ROOT, allow_dirty_stash=allow_stash)
        ok = bool(res.get("ok"))
        return _emit_output(
            args,
            command="update.apply",
            ok=ok,
            exit_code=0 if ok else 1,
            data=res,
            error="" if ok else str(res.get("error") or "应用更新失败"),
            t0=t0,
            text_lines=[str(res.get("message") or res.get("error") or "")],
        )

    return _emit_output(args, command="update", ok=False, exit_code=2, data={}, error=f"不支持的 update 操作：{action}", t0=t0)
