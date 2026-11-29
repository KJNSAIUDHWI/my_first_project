# -*- coding: utf-8 -*-
"""防竞争冒险的多会话 AI Agent 调度器（同会话严格串行、跨会话真正并发、全程密钥脱敏）。"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine import run_log as _run_log  # noqa: E402
from apps.workbench.agent_detect import (  # noqa: E402
    PROVIDER_META,
    _now_str,
    extract_inline_secrets,
    scrub_text,
)
from apps.workbench.agent_prompt import (  # noqa: E402
    build_agent_command,
    build_computer_use_prompt,
    parse_agent_json_output,
)

class AiSessionManager:
    """防竞争冒险的多会话 Agent 管理器：
    - 同一 chat_id 严格单实例串行（队内顺序执行 + --resume 续上下文），绝不并发打架；
    - 不同 chat_id（多标签页或 8888 + 8904 同时开启）各自独立子进程真正并发执行。
    """

    def __init__(
        self,
        root: Path,
        batches_root: Path,
        *,
        publish_cb: Callable[[dict[str, Any]], None] | None = None,
        config_loader: Callable[[], dict[str, Any]] | None = None,
        env_builder: Callable[[], dict[str, str]] | None = None,
    ):
        self.root = Path(root).resolve()
        self.batches_root = Path(batches_root).resolve()
        self._publish = publish_cb or (lambda _ev: None)
        self._load_cfg = config_loader or (lambda: {})
        self._base_env = env_builder or (lambda: dict(os.environ))
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._procs: dict[str, subprocess.Popen] = {}
        self._queues: dict[str, queue.Queue] = {}
        self._workers: dict[str, threading.Thread] = {}
        self._last_chat_id: str = ""

    def _new_session_record(self, chat_id: str, *, surface: str = "workbench", provider: str = "auto", mode: str = "yolo", title: str = "") -> dict[str, Any]:
        return {
            "chat_id": chat_id,
            "title": title or ("审阅助手" if surface == "review" else "控制台助手"),
            "surface": surface,
            "running": False,
            "queued": 0,
            "provider": provider,
            "provider_label": "",
            "mode": mode,
            "status": "idle",
            "session_id": "",
            "response": "",
            "usage": {},
            "logs": [],
            "messages": [],
            "error": "",
            "started_at": "",
            "finished_at": "",
            "updated_at": _now_str(),
        }

    def snapshot_session(self, chat_id: str) -> dict[str, Any] | None:
        with self._lock:
            s = self._sessions.get(chat_id)
            if not s:
                return None
            return self._copy_session(s)

    @staticmethod
    def _copy_session(s: dict[str, Any]) -> dict[str, Any]:
        out = dict(s)
        out["logs"] = list(s.get("logs") or [])
        out["messages"] = [dict(m) for m in (s.get("messages") or [])[-40:]]
        out["usage"] = dict(s.get("usage") or {})
        return out

    def list_sessions(self, *, surface: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._sessions.values())
            if surface:
                items = [s for s in items if s.get("surface") == surface]
            items.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
            return [self._copy_session(s) for s in items]

    def legacy_snapshot(self) -> dict[str, Any]:
        """向后兼容旧 /api/ai/status 的单 ai_job 快照字段。"""
        with self._lock:
            if self._last_chat_id and self._last_chat_id in self._sessions:
                return self._copy_session(self._sessions[self._last_chat_id])
            if self._sessions:
                first = next(iter(self._sessions.values()))
                return self._copy_session(first)
        return self._new_session_record("default")

    def create_session(self, *, surface: str = "workbench", provider: str = "auto", mode: str = "yolo", title: str = "") -> dict[str, Any]:
        cid = f"chat_{uuid.uuid4().hex[:8]}"
        with self._lock:
            rec = self._new_session_record(cid, surface=surface, provider=provider, mode=mode, title=title)
            self._sessions[cid] = rec
            self._last_chat_id = cid
            return self._copy_session(rec)

    def delete_session(self, chat_id: str) -> dict[str, Any]:
        self.stop_session(chat_id)
        with self._lock:
            existed = chat_id in self._sessions
            self._sessions.pop(chat_id, None)
            self._queues.pop(chat_id, None)
            if self._last_chat_id == chat_id:
                self._last_chat_id = next(iter(self._sessions.keys()), "")
        return {"ok": True, "deleted": existed, "chat_id": chat_id}

    def submit_turn(
        self,
        *,
        chat_id: str = "",
        surface: str = "workbench",
        provider: str = "auto",
        mode: str = "yolo",
        user_message: str = "",
        full_prompt: str = "",
        session_id: str = "",
        attach: list[str] | None = None,
        command_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """向指定对话投递一轮指令：同 chat_id 严格单实例队列串行，不同 chat_id 真正并发。"""
        cfg = self._load_cfg()
        safe_mode = mode if mode in ("yolo", "guarded", "plan") else "yolo"
        inline_secrets = extract_inline_secrets(user_message)
        masked_user_msg = scrub_text(user_message or "(自动诊断)", inline_secrets)

        with self._lock:
            cid = str(chat_id or "").strip()
            if not cid:
                cid = f"chat_{uuid.uuid4().hex[:8]}"
            rec = self._sessions.get(cid)
            if rec is None:
                title = (masked_user_msg[:18] + "…") if len(masked_user_msg) > 18 else masked_user_msg
                rec = self._new_session_record(cid, surface=surface, provider=provider, mode=safe_mode, title=title)
                self._sessions[cid] = rec
            if session_id:
                rec["session_id"] = session_id
            effective_sid = str(rec.get("session_id") or "")
            self._last_chat_id = cid

        # 先校验 CLI 是否可用（支持测试注入 command_override）
        spec = command_override or build_agent_command(
            full_prompt or user_message,
            self.root,
            provider=provider,
            mode=safe_mode,
            session_id=effective_sid,
            attach=attach,
            cfg=cfg,
        )
        if not spec.get("ok"):
            return {
                "ok": False,
                "headless": False,
                "chat_id": cid,
                "provider": spec.get("provider") or "clipboard",
                "error": spec.get("error") or "未检测到可用 CLI Agent",
                "detected": spec.get("detected"),
            }

        turn_payload = {
            "chat_id": cid,
            "surface": surface,
            "provider": spec["provider"],
            "provider_label": spec.get("provider_label") or spec["provider"],
            "mode": safe_mode,
            "user_message": user_message,
            "masked_user_msg": masked_user_msg,
            "full_prompt": full_prompt or user_message,
            "attach": list(attach or []),
            "inline_secrets": inline_secrets,
            "command_override": command_override,
        }

        with self._lock:
            rec = self._sessions[cid]
            rec["provider"] = spec["provider"]
            rec["provider_label"] = spec.get("provider_label") or spec["provider"]
            rec["mode"] = safe_mode
            rec["messages"].append({
                "role": "user",
                "text": masked_user_msg,
                "attach": [Path(a).name for a in (attach or []) if a],
                "ts": _now_str(),
            })
            rec["updated_at"] = _now_str()
            q = self._queues.get(cid)
            if q is None:
                q = queue.Queue()
                self._queues[cid] = q
            was_running = bool(rec.get("running"))
            q.put(turn_payload)
            rec["queued"] = q.qsize()
            worker = self._workers.get(cid)
            if worker is None or not worker.is_alive():
                t = threading.Thread(target=self._session_worker_loop, args=(cid,), daemon=True, name=f"ai-{cid}")
                self._workers[cid] = t
                t.start()
            snap = self._copy_session(rec)

        return {
            "ok": True,
            "headless": True,
            "queued": was_running,
            "chat_id": cid,
            "provider": spec["provider"],
            "provider_label": spec.get("provider_label") or spec["provider"],
            "mode": safe_mode,
            "session": snap,
            "message": (
                f"同一对话正在执行中，已自动排入单实例队列（防竞争冒险，排队 {snap['queued']} 条）"
                if was_running
                else f"已启动 {spec.get('provider_label') or spec['provider']}（{safe_mode} 模式）"
            ),
        }

    def _session_worker_loop(self, chat_id: str) -> None:
        while True:
            with self._lock:
                q = self._queues.get(chat_id)
                rec = self._sessions.get(chat_id)
            if q is None or rec is None:
                return
            try:
                turn = q.get(timeout=0.5)
            except queue.Empty:
                with self._lock:
                    if chat_id in self._queues and self._queues[chat_id].empty():
                        self._workers.pop(chat_id, None)
                        return
                continue
            try:
                self._execute_one_turn(chat_id, turn)
            finally:
                q.task_done()
                with self._lock:
                    if chat_id in self._sessions and chat_id in self._queues:
                        self._sessions[chat_id]["queued"] = self._queues[chat_id].qsize()

    def _execute_one_turn(self, chat_id: str, turn: dict[str, Any]) -> None:
        t0 = time.monotonic()
        secrets_list = list(turn.get("inline_secrets") or [])
        with self._lock:
            rec = self._sessions.get(chat_id)
            if rec is None:
                return
            cur_sid = str(rec.get("session_id") or "")
            rec["running"] = True
            rec["status"] = "running"
            rec["error"] = ""
            rec["response"] = ""
            rec["started_at"] = _now_str()
            rec["finished_at"] = ""
            rec["updated_at"] = _now_str()
            rec["logs"].append(f"[{_now_str()}] 启动 {turn['provider_label']}（模式：{turn['mode']}，会话：{chat_id}）...")
            if len(rec["logs"]) > 200:
                rec["logs"] = rec["logs"][-200:]
            snap0 = self._copy_session(rec)

        self._publish({
            "source": "ai",
            "step": "ai",
            "chat_id": chat_id,
            "surface": turn["surface"],
            "status": "running",
            "message": f"{turn['provider_label']} 正在处理（{turn['mode']}）...",
            "ai_snapshot": snap0,
        })

        # 重新构造命令，确保队列中后续轮次携带上一轮刚拿到的 --resume session_id！
        cfg = self._load_cfg()
        spec = turn.get("command_override") or build_agent_command(
            turn["full_prompt"],
            self.root,
            provider=turn["provider"],
            mode=turn["mode"],
            session_id=cur_sid,
            attach=turn.get("attach"),
            cfg=cfg,
        )
        if not spec.get("ok"):
            with self._lock:
                rec = self._sessions.get(chat_id)
                if rec:
                    rec["running"] = False
                    rec["status"] = "error"
                    rec["error"] = str(spec.get("error") or "无法构造 CLI 命令")
                    rec["finished_at"] = _now_str()
                    rec["updated_at"] = _now_str()
                    snap_err = self._copy_session(rec)
                else:
                    snap_err = None
            if snap_err:
                self._publish({"source": "ai", "step": "ai", "chat_id": chat_id, "surface": turn["surface"], "status": "error", "message": snap_err["error"], "ai_snapshot": snap_err})
            return

        cmd = spec["cmd"]
        env = {**self._base_env(), **(spec.get("env_patch") or {})}
        creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        out_lines: list[str] = []
        err_lines: list[str] = []
        rc = -1
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=spec["cwd"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=creation,
            )
            with self._lock:
                self._procs[chat_id] = proc

            def _drain_err():
                assert proc.stderr is not None
                for ln in proc.stderr:
                    t = scrub_text(ln.rstrip(), secrets_list)
                    if not t:
                        continue
                    err_lines.append(t)
                    with self._lock:
                        r = self._sessions.get(chat_id)
                        if r is not None:
                            r["logs"].append(f"[stderr] {t[:300]}")
                            if len(r["logs"]) > 200:
                                r["logs"] = r["logs"][-200:]

            eth = threading.Thread(target=_drain_err, daemon=True, name=f"ai-err-{chat_id}")
            eth.start()

            assert proc.stdout is not None
            for line in proc.stdout:
                txt = scrub_text(line.rstrip("\r\n"), secrets_list)
                if not txt.strip():
                    continue
                out_lines.append(txt)
                stripped = txt.strip()
                if stripped.startswith("{") and stripped.endswith("}"):
                    try:
                        parsed = json.loads(stripped)
                        if isinstance(parsed, dict):
                            with self._lock:
                                r = self._sessions.get(chat_id)
                                if r is not None:
                                    sid = parsed.get("sessionId") or parsed.get("session_id")
                                    if sid:
                                        r["session_id"] = str(sid)
                                    if isinstance(parsed.get("usage"), dict):
                                        r["usage"] = parsed["usage"]
                                    if isinstance(parsed.get("response"), str):
                                        r["response"] = scrub_text(parsed["response"], secrets_list)
                                    elif isinstance(parsed.get("delta"), str):
                                        r["response"] += scrub_text(parsed["delta"], secrets_list)
                                    snap_live = self._copy_session(r)
                                else:
                                    snap_live = None
                            if snap_live:
                                self._publish({
                                    "source": "ai", "step": "ai", "chat_id": chat_id,
                                    "surface": turn["surface"], "status": "running",
                                    "message": f"{turn['provider_label']} 输出更新",
                                    "ai_snapshot": snap_live,
                                })
                    except ValueError:
                        pass

            rc = proc.wait()
            eth.join(timeout=1.5)
            for pipe in (proc.stdout, proc.stderr):
                try:
                    if pipe is not None:
                        pipe.close()
                except Exception:
                    pass
            whole_stdout = "\n".join(out_lines)
            parsed_final = parse_agent_json_output(turn["provider"], whole_stdout)

            with self._lock:
                self._procs.pop(chat_id, None)
                r = self._sessions.get(chat_id)
                if r is None:
                    return
                was_stopped = r.get("status") == "stopped"
                if parsed_final["session_id"]:
                    r["session_id"] = parsed_final["session_id"]
                if parsed_final["usage"]:
                    r["usage"] = parsed_final["usage"]
                if parsed_final["response"]:
                    r["response"] = scrub_text(parsed_final["response"], secrets_list)
                elif not r["response"] and out_lines:
                    r["response"] = scrub_text("\n".join(out_lines[-40:]), secrets_list)
                r["running"] = False
                r["finished_at"] = _now_str()
                r["updated_at"] = _now_str()
                if was_stopped:
                    r["status"] = "stopped"
                elif rc == 0:
                    r["status"] = "done"
                else:
                    r["status"] = "error"
                    err_tail = "\n".join(err_lines[-6:]).strip()
                    r["error"] = f"{turn['provider_label']} 退出码 {rc}" + (f"：{err_tail}" if err_tail else "")
                    if not r["response"] and err_tail:
                        r["response"] = err_tail
                r["messages"].append({
                    "role": "assistant",
                    "text": r["response"] or r["error"] or "(无文本回复)",
                    "status": r["status"],
                    "ts": _now_str(),
                })
                final_snap = self._copy_session(r)

            dur_ms = round((time.monotonic() - t0) * 1000.0, 1)
            _run_log.append_cli_log(
                self.batches_root,
                command=f"ai.{turn['provider']}",
                argv=[cmd[0], "--mode", turn["mode"], "--surface", turn["surface"]],
                source="ai",
                actor=turn["provider"],
                exit_code=rc,
                duration_ms=dur_ms,
                ok=(rc == 0),
                session_id=final_snap.get("session_id") or chat_id,
                message=f"{turn['provider']} ({turn['mode']}) 完成" if rc == 0 else f"{turn['provider']} 失败 (rc={rc})",
                detail={"chat_id": chat_id, "surface": turn["surface"], "usage": final_snap.get("usage") or {}},
            )
            self._publish({
                "source": "ai",
                "step": "ai",
                "chat_id": chat_id,
                "surface": turn["surface"],
                "status": final_snap["status"],
                "message": f"{turn['provider_label']} 执行完成" if rc == 0 else f"{turn['provider_label']} 结束（{final_snap['status']}）",
                "ai_snapshot": final_snap,
            })
        except Exception as exc:
            err_s = scrub_text(str(exc), secrets_list)
            with self._lock:
                self._procs.pop(chat_id, None)
                r = self._sessions.get(chat_id)
                if r is not None:
                    r["running"] = False
                    r["status"] = "error"
                    r["error"] = err_s
                    r["finished_at"] = _now_str()
                    r["updated_at"] = _now_str()
                    r["messages"].append({"role": "assistant", "text": f"启动异常：{err_s}", "status": "error", "ts": _now_str()})
                    snap_exc = self._copy_session(r)
                else:
                    snap_exc = None
            if snap_exc:
                self._publish({"source": "ai", "step": "ai", "chat_id": chat_id, "surface": turn["surface"], "status": "error", "message": f"启动失败：{err_s}", "ai_snapshot": snap_exc})

    def stop_session(self, chat_id: str = "") -> dict[str, Any]:
        with self._lock:
            target = str(chat_id or self._last_chat_id or "").strip()
            if not target or target not in self._sessions:
                return {"ok": True, "message": "当前没有运行中的 AI 对话"}
            rec = self._sessions[target]
            proc = self._procs.get(target)
            # 清空待执行队列
            q = self._queues.get(target)
            if q is not None:
                while not q.empty():
                    try:
                        q.get_nowait()
                        q.task_done()
                    except Exception:
                        break
            rec["queued"] = 0
            if not rec.get("running") and proc is None:
                return {"ok": True, "chat_id": target, "message": "当前对话未在运行"}
            rec["status"] = "stopped"
            rec["updated_at"] = _now_str()
        if proc and proc.poll() is None:
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=5)
                else:
                    proc.terminate()
                    proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._publish({"source": "ai", "step": "ai", "chat_id": target, "status": "stopped", "message": "已停止 AI 对话任务"})
        return {"ok": True, "chat_id": target, "message": "已停止 AI 对话任务"}

    def stop_all(self) -> None:
        with self._lock:
            ids = list(self._sessions.keys())
        for cid in ids:
            try:
                self.stop_session(cid)
            except Exception:
                pass
