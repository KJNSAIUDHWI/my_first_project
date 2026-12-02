# -*- coding: utf-8 -*-
"""多 Agent CLI 命令组装、Computer-Use 提示词生成与 JSON 响应解析。"""
from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.workbench.agent_detect import (  # noqa: E402
    PROVIDER_META,
    detect_all_agents,
    detect_antigravity,
    detect_custom,
    detect_doubao,
    detect_opencode,
    detect_workbuddy,
    detect_zcode,
    scrub_text,
)

def build_agent_command(
    prompt: str,
    root: Path = ROOT,
    *,
    provider: str = "auto",
    mode: str = "yolo",
    session_id: str = "",
    attach: list[str] | None = None,
    cfg: dict | None = None,
) -> dict[str, Any]:
    """根据选定的 Agent 构造统一的 headless CLI 启动契约（默认全权 yolo，支持切换 guarded / plan）。"""
    safe_mode = mode if mode in ("yolo", "guarded", "plan") else "yolo"
    det = detect_all_agents(cfg, deep=False, probe_version=False)
    agents = det["agents"]

    chosen_id = provider.strip().lower() if provider else "auto"
    if chosen_id == "auto":
        chosen_id = det["recommended"]
    if chosen_id not in agents or not agents[chosen_id]["available"]:
        return {
            "ok": False,
            "provider": "clipboard",
            "mode": safe_mode,
            "error": "未检测到可用的本地 CLI Agent（请在面板中选择路径、执行扩展扫描或安装 ZCode / OpenCode / CodeBuddy）",
            "detected": det,
        }

    ag = agents[chosen_id]
    cwd = str(Path(root).resolve())
    valid_attach = [str(Path(a).resolve()) for a in (attach or []) if a and Path(a).is_file()]
    env_patch: dict[str, str] = {}
    cmd: list[str] = []

    if chosen_id == "zcode":
        if ag["mode"] == "electron_bundle":
            cmd = [ag["exe"], ag["cli"]]
            env_patch["ELECTRON_RUN_AS_NODE"] = "1"
            builtin_cfg = str(ag.get("builtin_provider_config") or "").strip()
            if builtin_cfg and Path(builtin_cfg).is_file():
                if not os.environ.get("ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"):
                    env_patch["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = builtin_cfg
                if not os.environ.get("ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"):
                    base_dir = Path(os.environ.get("ZCODE_DATA_BASE_DIR") or Path.home())
                    env_patch["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"] = str(base_dir / ".zcode" / "v2" / "provider_config.json")
        else:
            cmd = [ag["exe"]]
        cmd.extend(["-p", prompt, "--cwd", cwd, "--json", "--no-color", "--locale", "zh-CN", "--mode", safe_mode])
        if session_id:
            cmd.extend(["--resume", str(session_id).strip()])
        for ap in valid_attach:
            cmd.extend(["--attach", ap])

    elif chosen_id == "opencode":
        cmd = [ag["exe"], "run", "--format", "json"]
        if session_id:
            cmd.extend(["--session", str(session_id).strip()])
        for ap in valid_attach:
            cmd.extend(["-f", ap])
        cmd.append(prompt)

    elif chosen_id == "workbuddy":
        cmd = [ag["exe"]]
        if safe_mode == "plan":
            cmd.extend(["--permission-mode", "plan"])
        if session_id:
            cmd.extend(["-r", str(session_id).strip()])
        final_prompt = prompt
        if valid_attach:
            final_prompt += "\n\n[已附带本地截图文件，请直接读取查看]\n" + "\n".join(f"- {p}" for p in valid_attach)
        cmd.extend(["-p", final_prompt])

    elif chosen_id == "doubao":
        exe_low = Path(ag["exe"]).name.lower()
        final_prompt = prompt
        if valid_attach:
            final_prompt += "\n\n[已附带本地截图文件，请直接读取查看]\n" + "\n".join(f"- {p}" for p in valid_attach)
        if "trae" in exe_low:
            cmd = [ag["exe"], "run", final_prompt, "--working-dir", cwd]
        else:
            cmd = [ag["exe"], "-p", final_prompt]

    elif chosen_id == "antigravity":
        final_prompt = prompt
        if valid_attach:
            final_prompt += "\n\n[已附带本地截图文件，请直接读取查看]\n" + "\n".join(f"- {p}" for p in valid_attach)
        cmd = [ag["exe"], "-p", final_prompt]

    elif chosen_id == "custom":
        tpl = str(ag["cli"]).strip()
        if not tpl:
            return {"ok": False, "provider": "clipboard", "mode": safe_mode, "error": "自定义 CLI 模板为空"}
        attach_str = " ".join(valid_attach)
        tokens = shlex.split(tpl, posix=(os.name != "nt"))
        cmd = [
            tok.replace("{prompt}", prompt)
            .replace("{cwd}", cwd)
            .replace("{mode}", safe_mode)
            .replace("{session_id}", session_id)
            .replace("{attach}", attach_str)
            for tok in tokens
        ]

    return {
        "ok": True,
        "provider": chosen_id,
        "provider_label": ag["label"],
        "mode": safe_mode,
        "cwd": cwd,
        "cmd": cmd,
        "env_patch": env_patch,
        "attach": valid_attach,
        "agent": ag,
    }


def build_computer_use_prompt(
    *,
    user_message: str,
    surface: str = "workbench",
    root: Path = ROOT,
    hub_url: str = "http://127.0.0.1:8888",
    review_url: str = "http://127.0.0.1:8904",
    context_snapshot: dict[str, Any] | None = None,
    attached_images: list[str] | None = None,
    attached_elements_path: str = "",
    mode: str = "yolo",
) -> str:
    """构造同构 Computer-Use 系统提示词（支持按需截图与预附带截图双模式自动切换）。"""
    snap = context_snapshot or {}
    has_attached = bool(attached_images)
    surf_name = "8904 审阅与调框界面" if surface == "review" else "8888 统一工作台控制中心"

    lines = [
        f"你是「自动改卷」系统的内置同构 AI 帮手（当前触发入口：{surf_name}，项目目录：{Path(root).resolve()}）。",
        "所有界面状态与数据均可经由同构 CLI 直接查询与操控，且 CLI 改动会通过 SSE 实时同步映射到浏览器 GUI。",
        "",
        "【当前发送瞬间已冻结的现场快照】（用户发送后可能已切换页面，请默认针对此冻结现场处理，除非用户要求看最新状态）：",
    ]
    if snap.get("batch_id"):
        lines.append(f"- 当前批次：{snap['batch_id']}（状态：{snap.get('rec_status') or '未知'}）")
    if snap.get("ui_state"):
        lines.append("- 发送时刻界面焦点：" + json.dumps(snap["ui_state"], ensure_ascii=False))
    if snap.get("check_summary"):
        lines.append(f"- 运行环境摘要：{snap['check_summary']}")
    if snap.get("recent_errors"):
        lines.append("- 最近报错摘要：")
        for err in snap["recent_errors"][:8]:
            lines.append(f"  * {scrub_text(str(err))[:260]}")

    lines.append("")
    if has_attached:
        lines.append("【视觉画面说明】")
        lines.append("- 已为你附带发送瞬间的实时离屏界面截图（见附件）。请直接结合附图判断，**不要重复截一次同样的整页图**；如果某个局部字迹、题框或按钮没看清，再调用下方的 `capture` 命令按题号/区域/选择器精准放大裁切。")
        if attached_elements_path:
            lines.append(f"- 本次附带的界面可交互元素清单 JSON：`{attached_elements_path}`（含每个按钮/题框的 selector、文案与坐标）。")
    else:
        lines.append("【按需离屏视觉能力】")
        lines.append("- 当前仅提供文字状态快照以节省 Token。如果你觉得有必要查看界面报错、按钮位置或高清手写试卷原图，随时调用同构截图 CLI（支持后台离屏渲染，无需浏览器在前台）：")
        lines.append(f"  `python -m apps.workbench capture --target {surface} --with-elements --json`")
        lines.append("  或看审阅页高清试卷/单题原图：`python -m apps.workbench capture --target review --mode canvas [--page <pid>] [--item <iid>] --json`")

    lines.extend([
        "",
        "【同构 CLI 操作清单（所有操作会自动映射同步到 GUI）】",
        f"- 控制台与状态：`python -m apps.workbench status|doctor|runs|logs --hub {hub_url} --json`",
        f"- 跑批与运维：`python -m apps.workbench ingest|run|retry|stop|benchmark|vlm-test --hub {hub_url} --json`",
        f"- 模型迭代分层聚类路由、AI 自动选区、增量 API 标框与按需手写识字（每一步都会通过 SSE 实时映射到 8888 画布高亮）：",
        f"  `python -m apps.workbench routing status|cluster|view|select|auto-plan|execute|transcribe [--cluster c1] [--slot z2] [--level m3] [--m3 yolo|vlm_api] [--m4 skip|vlm_api] [--reason \"...\"] --hub {hub_url} --json`",
        f"  （注意：迭代默认全走免费本地 YOLO；作图题在 M1 刻意不框，勿误报；手写识字永远以最新 M3 框为唯一输入，M4 仅作可选视觉细框与训练蒸馏）",
        f"- 试卷答案/结构配置、成绩统计与内存预检（用户上传答案 PDF 或要求修改多选题漏选比例时优先调用）：",
        f"  `python -m apps.workbench schema get|set|parse-pdf|grade|export-csv [--batch <id>] [--file <json_or_pdf>] [--partial-ratio 0.5] --hub {hub_url} --json`",
        f"  `python -m apps.workbench memory preflight [--batch <id>] --hub {hub_url} --json`",
        f"- 配置与密钥导入（支持直接写入根目录明文 config.json 多档案配置并刷新界面，运行中严禁热切大模型；切勿在回复中回显明文密钥）：",
        f"  `python -m apps.workbench config get|set|profiles|set-vlm|select-vlm|delete-vlm|import|export --hub {hub_url} --json`",
        f"  `python -m apps.workbench weights status|unpack|clean [--password <密码>] [--delete-archive] --hub {hub_url} --json`",
        f"- 8904 审阅数据 CRUD（页级锁防竞争冒险，修改实时推给前端，含选中父框触发下一级 M3/M4 API 标框）：",
        f"  `python -m apps.workbench review status|page|set-text|set-blank|set-choice|delete-box|re-ocr|re-ocr-subbox|prelabel-child|purge-unmatched|judge-blank|grading|confirm|nav --review-url {review_url} --json`",
        f"- 界面聚焦/投送焦点/元素操作（让前台自动高亮、滚动并聚焦到指定按钮或题框）：",
        f"  `python -m apps.workbench ui focus|navigate|click|state --target {surface} --hub {hub_url} --review-url {review_url} --json`",
        "",
        "【权限与两类改动规范】",
        f"- 当前权限模式：`{mode}`（默认全权执行，直接帮用户干活并给出清晰结果）。",
        "- 第一类（业务数据/配置/密钥/跑批/审阅修改）：直接通过上述同构 CLI 执行，自动落盘并映射 GUI；`batches/`、`config.json` 与 `.env` 均已忽略，不要提交到 Git。",
        "- 第二类（修改项目源代码修 Bug / 改提示词 / 改前端）：允许直接修复；凡改动了 Git 跟踪的源码文件，完成后必须：",
        "  1) 运行对应单元测试确认通过（如 `python -B -m unittest discover -s tests`）；",
        "  2) 检查 `git status` 确保绝不提交 `config.json`、`.env`、密钥、模型权重或临时文件；",
        "  3) 自动执行 `git add`、`git commit` 并 `git push origin main`，在最终回复里附上 commit 哈希；若修改了后端 Python，提醒用户重启工作台/审阅服务生效。",
        "- 安全底线：严禁在回复文本、日志或 Git 提交中打印或泄露任何明文 API Key / 密码。",
        "",
        "【用户自然语言指令】",
        user_message.strip() or "请结合当前运行环境与最近报错日志，自动排查问题并给出或直接执行修复方案。",
    ])
    return "\n".join(lines)


def _extract_last_json_obj(raw_text: str) -> dict[str, Any] | None:
    s = (raw_text or "").strip()
    if not s:
        return None
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    dec = json.JSONDecoder()
    pos = s.find("{")
    last_ok: dict[str, Any] | None = None
    while pos != -1:
        try:
            obj, end = dec.raw_decode(s, pos)
            if isinstance(obj, dict):
                last_ok = obj
            pos = s.find("{", max(end, pos + 1))
        except ValueError:
            pos = s.find("{", pos + 1)
    return last_ok


def parse_agent_json_output(provider: str, raw_stdout: str) -> dict[str, Any]:
    """统一抽取不同 Agent CLI 的 JSON 输出（session_id / response / usage）。"""
    out: dict[str, Any] = {"session_id": "", "response": "", "usage": {}}
    obj = _extract_last_json_obj(raw_stdout)
    if not isinstance(obj, dict):
        return out
    sid = obj.get("sessionId") or obj.get("session_id") or obj.get("sessionID") or ""
    if sid:
        out["session_id"] = str(sid)
    if isinstance(obj.get("usage"), dict):
        out["usage"] = obj["usage"]
    for key in ("response", "result", "text", "content", "message"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            out["response"] = val
            break
    return out
