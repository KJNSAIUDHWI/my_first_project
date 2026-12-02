# -*- coding: utf-8 -*-
"""工作台 SSE 事件总线、子服务生命周期与任务状态快照 Mixin。"""
from __future__ import annotations

import os
import queue
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.workbench import core, train_bridge


def _load_pricing_mod(root: Path = ROOT):
    root_s = str(root)
    if root_s not in sys.path:
        sys.path.insert(0, root_s)
    from engine import api_pricing  # noqa: E402
    return api_pricing


def _load_run_log_mod(root: Path = ROOT):
    root_s = str(root)
    if root_s not in sys.path:
        sys.path.insert(0, root_s)
    from engine import run_log  # noqa: E402
    return run_log


class EventBus:
    """进程内 SSE 广播总线：CLI 或后台任务发事件，所有网页实时高亮。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._subs: list[queue.Queue] = []
        self._recent: list[dict] = []

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=64)
        with self._lock:
            self._subs.append(q)
            recent = list(self._recent[-8:])
        for ev in recent:
            try:
                q.put_nowait(ev)
            except queue.Full:
                break
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, event: dict) -> None:
        event = {**event, "ts": event.get("ts") or core.now_str()}
        with self._lock:
            self._recent.append(event)
            if len(self._recent) > 40:
                self._recent = self._recent[-40:]
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except Exception:
                    pass


class WorkbenchServicesMixin:
    def _ensure_pricing_once_async(self) -> None:
        try:
            pricing_mod = _load_pricing_mod(self.root)
            if pricing_mod.load_pricing_cache(self.root):
                return
        except Exception:
            return

        def _bg():
            try:
                _load_pricing_mod(self.root).ensure_pricing_cache(self.root, force=False)
            except Exception:
                pass

        threading.Thread(target=_bg, daemon=True, name="pricing-init").start()


    def _estimate_api_cost(self, model: str, stats: dict, provider: str = "") -> dict | None:
        if not model:
            return None
        try:
            pricing_mod = _load_pricing_mod(self.root)
            return pricing_mod.estimate_cost(
                model_id=model,
                prompt_tokens=int(stats.get("prompt_tokens") or 0),
                completion_tokens=int(stats.get("completion_tokens") or 0),
                cached_tokens=int(stats.get("cached_tokens") or 0),
                provider=provider,
                pages=int(stats.get("pages") or stats.get("pages_done") or 0),
                reused=int(stats.get("reused") or 0),
                api_done=int(stats.get("api_done") or stats.get("api_success") or 0),
                root=self.root,
            )
        except Exception:
            return None


    def _utf8_env(self) -> dict:
        return dict(
            os.environ,
            PYTHONUTF8="1",
            PYTHONIOENCODING="utf-8",
            PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True",
        )


    def _resolve_frozen_vlm(self, profile_id: str | None = None) -> tuple[dict, dict]:
        """任务启动瞬间冻结本次所选 VLM 配置，返回 (完整内部配置, 对外脱敏摘要)。"""
        app_cfg = core._load_app_config_module(self.root)
        pid = str(profile_id or "").strip() or None
        full = app_cfg.resolve_vlm_profile(self.root, profile_id=pid, respect_env=True)
        summary = {
            "id": str(full.get("profile_id") or full.get("provider") or ""),
            "label": str(full.get("profile_label") or full.get("provider_label") or ""),
            "provider": str(full.get("provider") or ""),
            "model": str(full.get("model") or ""),
        }
        return full, summary


    def get_vlm_lock_status(self) -> dict:
        """检查当前是否有任何识别/补跑/蒸馏/答案解析任务正在运行（运行中严禁热切大模型）。"""
        active_jobs: list[dict] = []
        running_profile: dict | None = None
        with self._lock:
            pj = self.pipeline_job
            if pj.get("running"):
                kind = str(pj.get("kind") or "recognize")
                lbl = (
                    "手写识字 API"
                    if kind == "transcribe"
                    else ("失败图块补跑" if kind == "retry" else "自动识别流水线")
                )
                active_jobs.append({
                    "kind": f"pipeline:{kind}",
                    "label": lbl,
                    "batch_id": str(pj.get("batch_id") or ""),
                })
                if isinstance(pj.get("vlm_profile"), dict):
                    running_profile = dict(pj["vlm_profile"])
            rj = self.routing_job
            if rj.get("running"):
                rk = str(rj.get("kind") or "execute")
                lbl = "AI 自动选区" if rk == "auto_plan" else "API 标框蒸馏"
                active_jobs.append({
                    "kind": f"routing:{rk}",
                    "label": lbl,
                    "batch_id": str(rj.get("batch_id") or ""),
                })
                if running_profile is None and isinstance(rj.get("vlm_profile"), dict):
                    running_profile = dict(rj["vlm_profile"])
            pre = self.prelabel_job
            if pre.get("running") and str(pre.get("engine") or "") == "vlm_api":
                active_jobs.append({
                    "kind": "prelabel:vlm_api",
                    "label": f"{str(pre.get('task') or '').upper()} API 伪标注",
                    "batch_id": "",
                })
                if running_profile is None and isinstance(pre.get("vlm_profile"), dict):
                    running_profile = dict(pre["vlm_profile"])
            if int(getattr(self, "_schema_parse_active", 0) or 0) > 0:
                active_jobs.append({
                    "kind": "schema_parse",
                    "label": "标准答案流式解析",
                    "batch_id": "",
                })
                if running_profile is None and isinstance(getattr(self, "_schema_parse_profile", None), dict):
                    running_profile = dict(self._schema_parse_profile)

        # 同时检查跨进程租约（例如通过独立 CLI 启动的识别/补跑任务）
        if not active_jobs:
            lease = core.read_pipeline_lease(self.batches_root)
            if isinstance(lease, dict) and lease.get("active"):
                l_kind = str(lease.get("kind") or "recognize")
                lbl = "外部 CLI 补跑任务" if l_kind == "retry" else "外部 CLI 识别任务"
                active_jobs.append({
                    "kind": f"lease:{l_kind}",
                    "label": lbl,
                    "batch_id": str(lease.get("batch_id") or ""),
                })

        reasons = [
            f"{j['label']}" + (f"（{j['batch_id']}）" if j.get("batch_id") else "")
            for j in active_jobs
        ]
        return {
            "locked": bool(active_jobs),
            "reason": "、".join(reasons),
            "reasons": reasons,
            "active_jobs": active_jobs,
            "running_profile": running_profile,
        }


    @contextmanager
    def track_schema_parse(self, vlm_summary: dict | None = None):
        """追踪标准答案 VLM 解析运行区间，使解析期间同样触发运行中防热切锁并推送 SSE。"""
        with self._lock:
            self._schema_parse_active = int(getattr(self, "_schema_parse_active", 0) or 0) + 1
            if vlm_summary:
                self._schema_parse_profile = dict(vlm_summary)
        self.bus.publish({
            "source": "gui",
            "step": "vlm_lock",
            "status": "running",
            "vlm_lock": self.get_vlm_lock_status(),
            "message": "",
        })
        try:
            yield
        finally:
            with self._lock:
                self._schema_parse_active = max(0, int(getattr(self, "_schema_parse_active", 1) or 1) - 1)
                if self._schema_parse_active == 0:
                    self._schema_parse_profile = None
            self.bus.publish({
                "source": "gui",
                "step": "vlm_lock",
                "status": "done",
                "vlm_lock": self.get_vlm_lock_status(),
                "message": "",
            })


    def pipeline_job_snapshot(self) -> dict:
        with self._lock:
            snap = dict(self.pipeline_job)
            snap["logs"] = list(self.pipeline_job.get("logs") or [])
            if isinstance(snap.get("progress"), dict):
                snap["progress"] = dict(snap["progress"])
            if isinstance(snap.get("error_report"), dict):
                snap["error_report"] = dict(snap["error_report"])
            if isinstance(snap.get("exit_info"), dict):
                snap["exit_info"] = dict(snap["exit_info"])
            if isinstance(snap.get("result_summary"), dict):
                snap["result_summary"] = dict(snap["result_summary"])
        return snap


    def benchmark_job_snapshot(self) -> dict:
        with self._lock:
            snap = dict(self.benchmark_job)
            snap["logs"] = list(self.benchmark_job.get("logs") or [])
        return snap


    def train_job_snapshot(self) -> dict:
        with self._lock:
            snap = dict(self.train_job)
            snap["logs"] = list(self.train_job.get("logs") or [])
            snap["metrics"] = dict(self.train_job.get("metrics") or {})
        return snap


    def ai_job_snapshot(self) -> dict:
        return self.ai_manager.legacy_snapshot()


    def update_ui_state(self, payload: dict) -> dict:
        cid = str(payload.get("client_id") or "default").strip()[:64] or "default"
        snap = {
            "client_id": cid,
            "view": str(payload.get("view") or "overview")[:32],
            "batch_id": str(payload.get("batch_id") or "")[:96],
            "dialog": str(payload.get("dialog") or "")[:48],
            "scroll_y": int(payload.get("scroll_y") or 0),
            "arch_collapsed": bool(payload.get("arch_collapsed", False)),
            "recent_errors": [str(x)[:200] for x in (payload.get("recent_errors") or [])[:8]] if isinstance(payload.get("recent_errors"), list) else [],
            "_ts": time.time(),
        }
        with self._lock:
            self.ui_states[cid] = snap
        return snap


    def latest_ui_state(self, client_id: str = "") -> dict:
        with self._lock:
            now = time.time()
            stale = [k for k, v in self.ui_states.items() if now - float(v.get("_ts") or 0) > 600]
            for k in stale:
                self.ui_states.pop(k, None)
            if client_id and client_id in self.ui_states:
                d = dict(self.ui_states[client_id])
                d.pop("_ts", None)
                return d
            if not self.ui_states:
                return {}
            latest = dict(max(self.ui_states.values(), key=lambda x: float(x.get("_ts") or 0)))
            latest.pop("_ts", None)
            return latest


    def run_check(self, deep: bool = False) -> dict:
        self.bus.publish({"source": "gui", "step": "check", "status": "running", "message": "正在执行深度依赖导入与模型权重检查..." if deep else "正在检查运行环境与模型权重..."})
        rep = core.check_environment(self.root, self.batches_root, deep=deep)
        self.last_check = rep
        msg = "环境自检全部通过" if rep["ok"] else f"发现 {rep['error_count']} 项需要处理的问题"
        self.bus.publish({"source": "gui", "step": "check", "status": "done" if rep["ok"] else "error", "message": msg})
        return rep


    def _port_open(self, port: int, timeout: float = 0.25) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=timeout):
                return True
        except OSError:
            return False


    def service_snapshot(self) -> dict:
        out = {}
        ports = {"review": 8904, "annotate": 8900, "choice": 8905, "monitor": 8901}
        with self._lock:
            for tid, port in ports.items():
                info = self.procs.get(tid)
                alive = bool(info and info["proc"].poll() is None)
                if not alive:
                    # 也许外部手动启动了同一端口
                    alive = self._port_open(port, timeout=0.12)
                out[tid] = {"running": alive, "port": port, "extra": (info or {}).get("extra") or {}}
        return out


    def start_service(self, task_id: str, extra: dict | None = None) -> dict:
        extra = extra or {}
        ports = {"review": 8904, "annotate": 8900, "choice": 8905, "monitor": 8901}
        if task_id not in ports:
            raise ValueError(f"未知审核任务：{task_id}")
        port = ports[task_id]

        with self._lock:
            info = self.procs.get(task_id)
            need_restart = False
            active_for_review = None
            if task_id == "review":
                active_for_review = core.get_active_batch(self.batches_root)
                if not active_for_review:
                    raise ValueError("还没有导入批次，请先在主机导入试卷并跑自动识别")
                cur_rec_dir = str(Path(active_for_review["recognize_dir"]).resolve())
                if info:
                    prev_rec_dir = str((info.get("extra") or {}).get("recognize_dir") or "")
                    if prev_rec_dir and prev_rec_dir != cur_rec_dir:
                        need_restart = True
            if task_id == "annotate" and extra.get("m") and info:
                prev_m = (info.get("extra") or {}).get("m")
                if prev_m and prev_m != extra.get("m"):
                    need_restart = True
            if task_id == "monitor" and extra.get("run") and info:
                prev_run = (info.get("extra") or {}).get("run")
                if prev_run and prev_run != extra.get("run"):
                    need_restart = True

            if need_restart and info:
                if info["proc"].poll() is None:
                    info["proc"].terminate()
                    try:
                        info["proc"].wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        info["proc"].kill()
                self.procs.pop(task_id, None)
                time.sleep(0.25)
                info = None

            if info and info["proc"].poll() is None and self._port_open(port, 0.2):
                return {"ok": True, "task_id": task_id, "port": port, "already_running": True}
            if not need_restart and self._port_open(port, 0.2):
                return {"ok": True, "task_id": task_id, "port": port, "already_running": True}

            if task_id == "review":
                active = active_for_review or core.get_active_batch(self.batches_root)
                if not active:
                    raise ValueError("还没有导入批次，请先在主机导入试卷并跑自动识别")
                rec_dir = Path(active["recognize_dir"]).resolve()
                if not (rec_dir / "results.json").is_file():
                    raise ValueError("当前批次尚未完成自动识别，请先点「开始自动识别」")
                work_mode = core.get_work_mode(self.batches_root)
                cmd = [
                    sys.executable,
                    str(self.root / "apps" / "review" / "server.py"),
                    "--dir", str(rec_dir),
                    "--port", str(port),
                    "--hub-port", str(self.port),
                    "--work-mode", work_mode,
                    "--lan",
                ]
                extra = {**extra, "batch_id": active.get("batch_id", ""), "recognize_dir": str(rec_dir), "work_mode": work_mode}
            elif task_id == "annotate":
                m = extra.get("m") or "m1"
                if m not in ("m1", "m2", "m3", "m4"):
                    m = "m1"
                data_dir = self.root / "data" / m
                (data_dir / "images").mkdir(parents=True, exist_ok=True)
                cmd = [sys.executable, str(self.root / "apps" / "annotator" / "server.py"), "--data", str(data_dir), "--port", str(port), "--lan", "--no-browser"]
                extra = {**extra, "m": m}
            elif task_id == "choice":
                cmd = [sys.executable, str(self.root / "apps" / "choice_review" / "server.py"), "--port", str(port), "--lan"]
            elif task_id == "monitor":
                run_name = str(extra.get("run") or "").strip()
                cmd = [sys.executable, str(self.root / "apps" / "train_monitor" / "server.py"), "--port", str(port), "--no-browser"]
                if run_name:
                    train_root = (self.root / "train").resolve()
                    run_cand = (train_root / run_name).resolve()
                    if run_cand.parent != train_root:
                        raise ValueError("非法的训练记录路径")
                    cmd += ["--run", str(run_cand)]
                extra = {**extra, "run": run_name}
            else:
                raise ValueError(f"不支持的子服务：{task_id}")

            self.bus.publish({"source": "gui", "step": f"service_{task_id}", "status": "running", "message": f"正在启动 {task_id} 服务 (端口 {port})..."})
            creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            log_dir = self.batches_root / "_logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            err_log_path = log_dir / f"service_{task_id}.log"
            # 追加落盘 + 超过 10 MB 简单轮转，绝不在重启时截断历史日志，且同时保留 stdout 与 stderr
            try:
                if err_log_path.is_file() and err_log_path.stat().st_size > 10 * 1024 * 1024:
                    rot = log_dir / f"service_{task_id}.log.1"
                    if rot.exists():
                        rot.unlink(missing_ok=True)
                    err_log_path.replace(rot)
            except OSError:
                pass
            err_fh = err_log_path.open("a", encoding="utf-8", errors="replace")
            try:
                err_fh.write(f"\n=== [{core.now_str()}] START {task_id} port={port} ===\n")
                err_fh.flush()
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(self.root),
                    stdout=err_fh,
                    stderr=subprocess.STDOUT,
                    env=self._utf8_env(),
                    creationflags=creation,
                )
            finally:
                err_fh.close()
            self.procs[task_id] = {"proc": proc, "port": port, "cmd": cmd, "extra": extra, "started_at": core.now_str(), "err_log": str(err_log_path)}

        # 等待端口监听就绪（最多 15 秒）
        deadline = time.time() + 15.0
        while time.time() < deadline:
            if self._port_open(port, 0.25):
                self.bus.publish({"source": "gui", "step": f"service_{task_id}", "status": "done", "message": f"{task_id} 审核服务已就绪 (端口 {port})"})
                return {"ok": True, "task_id": task_id, "port": port, "already_running": False}
            if proc.poll() is not None:
                with self._lock:
                    if self.procs.get(task_id, {}).get("proc") is proc:
                        self.procs.pop(task_id, None)
                detail = ""
                try:
                    lines = [ln.strip() for ln in err_log_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                    if lines:
                        detail = f"（{lines[-1][:180]}）"
                except OSError:
                    pass
                raise RuntimeError(f"审核服务启动后立即退出（退出码 {proc.returncode}）{detail}")
            time.sleep(0.2)
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
        with self._lock:
            if self.procs.get(task_id, {}).get("proc") is proc:
                self.procs.pop(task_id, None)
        raise RuntimeError(f"等待审核服务端口 {port} 就绪超时")


    def stop_service(self, task_id: str) -> dict:
        with self._lock:
            info = self.procs.pop(task_id, None)
        if info and info["proc"].poll() is None:
            info["proc"].terminate()
            try:
                info["proc"].wait(timeout=3)
            except subprocess.TimeoutExpired:
                info["proc"].kill()
        if info and info.get("err_log"):
            try:
                with Path(info["err_log"]).open("a", encoding="utf-8", errors="replace") as fh:
                    fh.write(f"=== [{core.now_str()}] STOP {task_id} ===\n")
            except OSError:
                pass
        self.bus.publish({"source": "gui", "step": f"service_{task_id}", "status": "stopped", "message": f"已停止 {task_id} 服务"})
        return {"ok": True, "task_id": task_id}


    def shutdown_all(self) -> None:
        self._stop_event.set()
        try:
            self.ai_manager.stop_all()
        except Exception:
            pass
        if self.pipeline_job.get("running"):
            try:
                self.stop_pipeline()
            except Exception:
                pass
        if self.train_job.get("running"):
            try:
                self.stop_training()
            except Exception:
                pass
        with self._lock:
            ids = list(self.procs.keys())
        for tid in ids:
            try:
                self.stop_service(tid)
            except Exception:
                pass
