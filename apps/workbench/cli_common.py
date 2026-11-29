# -*- coding: utf-8 -*-
"""统一工作台 CLI 公共工具：参数脱敏、Hub/Review HTTP 客户端、JSON/人类可读输出与轮询。"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.workbench import core  # noqa: E402
from engine import run_log  # noqa: E402

_SENSITIVE_CLI_FLAGS = {"--api-key", "--password", "--token", "--secret", "--key"}


def _sanitize_argv(argv: list[str]) -> list[str]:
    """脱敏 CLI 参数列表，防止把命令行传入的密钥或密码写入 cli-*.jsonl 日志。"""
    out: list[str] = []
    hide_next = False
    for tok in argv:
        if hide_next:
            out.append("***")
            hide_next = False
            continue
        low = tok.lower()
        if low in _SENSITIVE_CLI_FLAGS:
            out.append(tok)
            hide_next = True
            continue
        matched_eq = False
        for fl in _SENSITIVE_CLI_FLAGS:
            if low.startswith(fl + "="):
                out.append(tok.split("=", 1)[0] + "=***")
                matched_eq = True
                break
        if matched_eq:
            continue
        out.append(run_log.mask_secret(tok))
    return out


def _review_request(review_url: str, method: str, path: str, payload: dict | None = None, timeout: float = 15.0) -> tuple[bool, int, dict]:
    url = f"{review_url.rstrip('/')}{path}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"X-AutoGrade-Internal": "cli"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            return True, resp.status, body if isinstance(body, dict) else {"value": body}
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8", errors="replace"))
        except Exception:
            body = {"ok": False, "error": f"HTTP {exc.code}: {exc.reason}"}
        return False, exc.code, body if isinstance(body, dict) else {"ok": False, "error": str(body)}
    except Exception as exc:
        return False, 0, {"ok": False, "error": str(exc)}


def _hub_url(args) -> str:
    return str(getattr(args, "hub", None) or "http://127.0.0.1:8888").rstrip("/")


def _hub_request(hub: str, method: str, path: str, payload: dict | None = None, timeout: float = 10.0) -> tuple[bool, int, dict]:
    url = f"{hub.rstrip('/')}{path}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            return True, resp.status, body if isinstance(body, dict) else {"value": body}
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8", errors="replace"))
        except Exception:
            body = {"ok": False, "error": f"HTTP {exc.code}: {exc.reason}"}
        return False, exc.code, body if isinstance(body, dict) else {"ok": False, "error": str(body)}
    except Exception as exc:
        return False, 0, {"ok": False, "error": str(exc)}


def _hub_alive(hub: str, timeout: float = 1.5) -> bool:
    ok, code, body = _hub_request(hub, "GET", "/api/health", timeout=timeout)
    return bool(ok and code == 200 and body.get("ok"))


def _emit_output(args, *, command: str, ok: bool, exit_code: int, data: dict[str, Any], error: str = "", t0: float = 0.0, text_lines: list[str] | None = None) -> int:
    dur_ms = round((time.monotonic() - t0) * 1000.0, 1) if t0 else 0.0
    try:
        run_log.append_cli_log(
            core.DEFAULT_BATCHES_ROOT,
            command=command,
            argv=_sanitize_argv(sys.argv[1:]),
            source="cli",
            actor="cli",
            exit_code=exit_code,
            duration_ms=dur_ms,
            ok=ok,
            batch_id=str(data.get("batch_id") or (data.get("active_batch") or {}).get("batch_id") or ""),
            message=run_log.mask_secret(error or f"cli {command} {'ok' if ok else 'failed'}"),
        )
    except Exception:
        pass

    if getattr(args, "json", False):
        envelope: dict[str, Any] = {
            "ok": bool(ok),
            "command": command,
            "exit_code": int(exit_code),
            "duration_ms": dur_ms,
            "error": str(error or ""),
            "data": data,
        }
        # 保留常用顶层兼容键（不覆盖统一信封核心字段）
        for k, v in data.items():
            if k not in envelope:
                envelope[k] = v
        print(json.dumps(envelope, ensure_ascii=False, indent=2))
        return int(exit_code)

    if not getattr(args, "quiet", False):
        if text_lines:
            for ln in text_lines:
                print(ln)
        elif error:
            print(f"错误：{error}")
    return int(exit_code)


def _poll_hub_pipeline(hub: str, timeout_s: float = 3600.0, quiet: bool = False) -> tuple[bool, int, dict]:
    deadline = time.monotonic() + max(10.0, timeout_s)
    last_msg = ""
    while time.monotonic() < deadline:
        ok, _, ov = _hub_request(hub, "GET", "/api/overview", timeout=5.0)
        if not ok:
            time.sleep(1.0)
            continue
        pj = ov.get("pipeline_job") or {}
        logs = pj.get("logs") or []
        if not quiet and logs and logs[-1] != last_msg:
            last_msg = logs[-1]
            print(last_msg, flush=True)
        if not pj.get("running"):
            rc = int(pj.get("returncode") if pj.get("returncode") is not None else (0 if pj.get("status") in ("done", "warn") else 1))
            return (pj.get("status") in ("done", "warn") and rc == 0), rc, pj
        time.sleep(0.8)
    return False, 1, {"status": "timeout", "error": "等待工作台任务超时"}
