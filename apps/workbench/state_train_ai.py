# -*- coding: utf-8 -*-
"""工作台模型训练、离屏视觉采样与多 Agent AI 助手调度 Mixin。"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from apps.workbench import agent_providers, capture as capture_mod, core, train_bridge
from apps.workbench.state_services import HERE, _load_run_log_mod


class WorkbenchTrainAiMixin:
    def start_training(self, payload: dict) -> dict:
        task = str(payload.get("task") or "").strip()
        if task not in train_bridge.ALL_TASKS:
            return {"ok": False, "error": f"不支持的训练模块：{task}"}
        meta = train_bridge.TASK_META[task]
        hw = train_bridge.detect_hardware()
        purpose = train_bridge._sanitize_purpose(str(payload.get("purpose") or "工作台微调"))
        epochs = int(payload.get("epochs") or meta["default_epochs"])
        imgsz = int(payload.get("imgsz") or meta["default_imgsz"] or 0)
        device = str(payload.get("device") or hw["default_device"]).strip()
        is_cuda = device.lower() != "cpu" and hw["cuda"]
        batch = int(payload.get("batch") or (meta["default_batch_gpu"] if is_cuda else meta["default_batch_cpu"]))
        lr = float(payload.get("lr") or meta["default_lr"])

        from datetime import datetime
        run_name = f"{task}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{purpose}"

        with self._lock:
            if self.train_job["running"]:
                return {"ok": False, "error": f"已有训练任务正在运行：{self.train_job['run']}，请等待完成或先停止"}
            if self.pipeline_job["running"]:
                return {"ok": False, "error": "当前正在执行自动识别，请等识别结束或先停止后再启动训练"}
            if self.benchmark_job["running"]:
                return {"ok": False, "error": "当前正在执行本机测速，请等测速结束后再启动训练"}
            self.train_job = {
                "running": True,
                "task": task,
                "run": run_name,
                "epochs": epochs,
                "completed_epochs": 0,
                "metrics": {},
                "logs": [f"[{core.now_str()}] 启动 {meta['name']} 微调训练：{run_name}（epochs={epochs}, device={device}, batch={batch}）"],
                "status": "running",
                "returncode": None,
            }

        def worker():
            run_dir = self.root / "train" / run_name
            self.bus.publish({"source": "gui", "step": "train", "status": "running", "message": f"开始训练 {meta['name']} ({run_name})..."})
            cmd = [
                sys.executable, "-B", str(HERE / "train_bridge.py"), "run-train",
                "--task", task,
                "--run", run_name,
                "--purpose", purpose,
                "--epochs", str(epochs),
                "--batch", str(batch),
                "--device", device,
                "--lr", str(lr),
            ]
            if imgsz > 0 and task in train_bridge.YOLO_TASKS:
                cmd += ["--imgsz", str(imgsz)]

            creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            stop_tail = threading.Event()

            def tail_metrics_and_log():
                log_file = run_dir / "train.log"
                pos = 0
                while not stop_tail.is_set():
                    if log_file.is_file():
                        try:
                            with log_file.open("r", encoding="utf-8", errors="replace") as fh:
                                fh.seek(pos)
                                chunk = fh.read()
                                pos = fh.tell()
                            if chunk:
                                new_lines = [ln.rstrip() for ln in chunk.splitlines() if ln.strip()]
                                if new_lines:
                                    with self._lock:
                                        self.train_job["logs"].extend(new_lines)
                                        if len(self.train_job["logs"]) > 240:
                                            self.train_job["logs"] = self.train_job["logs"][-240:]
                        except Exception:
                            pass
                    metrics = train_bridge._read_latest_metrics(run_dir)
                    if metrics:
                        with self._lock:
                            self.train_job["metrics"] = metrics
                            self.train_job["completed_epochs"] = int(metrics.get("completed_epochs") or 0)
                    stop_tail.wait(2.0)

            tail_thread = threading.Thread(target=tail_metrics_and_log, daemon=True)
            tail_thread.start()

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(self.root),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=creation,
                )
                with self._lock:
                    self._train_proc = proc
                assert proc.stdout is not None
                for line in proc.stdout:
                    text = line.rstrip()
                    if not text:
                        continue
                    with self._lock:
                        self.train_job["logs"].append(text)
                        if len(self.train_job["logs"]) > 240:
                            self.train_job["logs"] = self.train_job["logs"][-240:]
                    self.bus.publish({"source": "gui", "step": "train", "status": "running", "message": text})
                rc = proc.wait()
                stop_tail.set()
                tail_thread.join(timeout=1.5)
                metrics = train_bridge._read_latest_metrics(run_dir)
                with self._lock:
                    was_stopped = self.train_job.get("status") == "stopped"
                    self._train_proc = None
                    self.train_job["running"] = False
                    self.train_job["returncode"] = rc
                    if metrics:
                        self.train_job["metrics"] = metrics
                        self.train_job["completed_epochs"] = int(metrics.get("completed_epochs") or 0)
                    if not was_stopped:
                        self.train_job["status"] = "done" if rc == 0 else "error"
                msg = (
                    f"{meta['name']} 训练已手动停止"
                    if was_stopped
                    else (f"{meta['name']} 训练完成！可在下方候补列表中点击「启用此权重」" if rc == 0 else f"{meta['name']} 训练退出异常（代码 {rc}），请查看日志")
                )
                self.bus.publish({"source": "gui", "step": "train", "status": "done" if rc == 0 else "error", "message": msg})
            except Exception as exc:
                stop_tail.set()
                with self._lock:
                    self._train_proc = None
                    self.train_job["running"] = False
                    self.train_job["status"] = "error"
                    self.train_job["logs"].append(f"异常：{exc}")
                self.bus.publish({"source": "gui", "step": "train", "status": "error", "message": f"启动训练失败：{exc}"})

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "run": run_name, "task": task}


    def stop_training(self) -> dict:
        with self._lock:
            proc = self._train_proc
            run_name = self.train_job.get("run") or ""
            if not self.train_job.get("running"):
                return {"ok": True, "message": "当前没有正在运行的训练任务"}
            self.train_job["status"] = "stopped"
            self.train_job["logs"].append(f"[{core.now_str()}] 收到停止指令，正在中止训练进程...")

        # 先尝试温和停止子训练进程（launch.json 记录的 train_pid）
        if run_name:
            launch = core.read_json(self.root / "train" / run_name / "launch.json", {}) or {}
            child_pid = launch.get("train_pid")
            if child_pid:
                try:
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/PID", str(child_pid), "/T", "/F"], capture_output=True, timeout=5)
                    else:
                        os.kill(int(child_pid), 15)
                except Exception:
                    pass
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self.bus.publish({"source": "gui", "step": "train", "status": "stopped", "message": f"已停止训练任务：{run_name}"})
        return {"ok": True, "message": f"已停止训练：{run_name}"}


    def _collect_frozen_context(self, surface: str, ui_state: dict | None = None) -> dict:
        active = core.get_active_batch(self.batches_root)
        rep = self.last_check or core.check_environment(self.root, self.batches_root, deep=False)
        recent_errors: list[str] = []
        if isinstance(ui_state, dict) and isinstance(ui_state.get("recent_errors"), list):
            recent_errors.extend(str(x) for x in ui_state["recent_errors"][:5])
        if self.pipeline_job.get("error_report"):
            er = self.pipeline_job["error_report"]
            recent_errors.append(f"[{er.get('module', '流水线')}] {er.get('title', '')}：{er.get('reason', '')}")
        if active:
            err_log = Path(active["recognize_dir"]) / "logs" / "errors.log"
            if err_log.is_file():
                try:
                    tail = [ln.strip() for ln in err_log.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()][-5:]
                    recent_errors.extend(tail)
                except OSError:
                    pass
        chk_sum = "全部就绪" if rep.get("ok") else f"发现 {rep.get('error_count', 0)} 项错误 / {rep.get('warning_count', 0)} 项提醒"
        rec_status = ""
        if active:
            rs = self._read_run_stats(Path(active["recognize_dir"]))
            if rs:
                rec_status = str(rs.get("status") or "")
        return {
            "surface": surface,
            "batch_id": active.get("batch_id", "") if active else "",
            "rec_status": rec_status,
            "check_summary": chk_sum,
            "ui_state": ui_state or (self.latest_ui_state() if surface == "workbench" else {}),
            "recent_errors": recent_errors[:8],
        }


    def perform_capture(self, payload: dict) -> dict:
        """统一离屏无遮挡截图入口（支持 8888 控制台无头渲染 & 8904 试卷高清合成/无头 UI 渲染）。"""
        target = str(payload.get("target") or "workbench").strip().lower()
        mode = str(payload.get("mode") or "auto").strip().lower()
        page_id = str(payload.get("page_id") or "").strip()
        item_id = str(payload.get("item_id") or "").strip()
        selector = str(payload.get("selector") or "").strip()
        crop = payload.get("crop")
        with_elements = bool(payload.get("with_elements", True))
        som = bool(payload.get("som", False))
        mirror_client = str(payload.get("mirror_client") or "").strip()
        width = int(payload.get("width") or 1440)
        height = int(payload.get("height") or 900)
        wait_ms = int(payload.get("wait_ms") or 1200)
        full_page = bool(payload.get("full_page", False))
        extra_query: dict[str, str] = {}
        for qk in ("view", "work_mode", "dialog", "expand_arch", "overview"):
            qv = str(payload.get(qk) or "").strip()
            if qv:
                extra_query[qk] = qv
        if page_id:
            extra_query["page"] = page_id
        if item_id:
            extra_query["item"] = item_id

        if target == "review":
            # 自动模式：若指定了 item_id / page_id 且未指定 CSS selector，默认优先走高清原图合成（快且字迹超清晰）
            use_canvas = (mode == "canvas") or (mode == "auto" and not selector and not som)
            if use_canvas:
                active = core.get_active_batch(self.batches_root)
                if not active:
                    return {"ok": False, "error": "当前没有活跃批次，无法截取审阅试卷图"}
                return capture_mod.capture_review_canvas(
                    Path(active["recognize_dir"]),
                    self.batches_root,
                    page_id=page_id,
                    item_id=item_id,
                    crop=crop,
                    with_elements=with_elements,
                )
            review_port = int(payload.get("review_port") or 8904)
            url = f"http://127.0.0.1:{review_port}/"
            res = capture_mod.capture_headless_ui(
                url,
                self.batches_root,
                target="review",
                mirror_client=mirror_client,
                selector=selector,
                crop=crop,
                width=width,
                height=height,
                with_elements=with_elements,
                som=som,
                wait_ms=wait_ms,
                extra_query=extra_query,
                full_page=full_page,
            )
            if not res.get("ok"):
                # 兜底退回高清原图合成
                active = core.get_active_batch(self.batches_root)
                if active:
                    fb = capture_mod.capture_review_canvas(
                        Path(active["recognize_dir"]),
                        self.batches_root,
                        page_id=page_id,
                        item_id=item_id,
                        crop=crop,
                        with_elements=with_elements,
                    )
                    if fb.get("ok"):
                        fb["fallback_reason"] = res.get("error", "")
                        return fb
            return res

        url = f"http://127.0.0.1:{self.port}/"
        return capture_mod.capture_headless_ui(
            url,
            self.batches_root,
            target="workbench",
            mirror_client=mirror_client,
            selector=selector,
            crop=crop,
            width=width,
            height=height,
            with_elements=with_elements,
            som=som,
            wait_ms=wait_ms,
            extra_query=extra_query,
            full_page=full_page,
        )


    def start_ai_helper(self, payload: dict) -> dict:
        """统一多 Agent、多会话、全权同构 Computer-Use 调度入口（8888 与 8904 共用）。"""
        rl = _load_run_log_mod(self.root)
        cfg = core.load_config(self.batches_root)
        pref = str(payload.get("provider") or cfg.get("ai_helper_provider") or "auto").strip().lower()
        default_mode = str(cfg.get("ai_default_mode") or "yolo").strip().lower()
        mode = str(payload.get("mode") or default_mode or "yolo").strip().lower()
        if mode not in ("yolo", "guarded", "plan"):
            mode = "yolo"
        surface = "review" if str(payload.get("surface") or "").strip().lower() == "review" else "workbench"
        chat_id = str(payload.get("chat_id") or "").strip()
        session_id = str(payload.get("session_id") or "").strip()
        raw_prompt = str(payload.get("prompt") or "").strip()
        note = str(payload.get("note") or "").strip()
        user_msg = note or raw_prompt
        ui_state = payload.get("ui_state") if isinstance(payload.get("ui_state"), dict) else None
        attach = [str(x) for x in (payload.get("attach") or []) if isinstance(x, str) and x.strip()]
        attach_elements_path = ""

        # 若用户勾选了「附带当前画面」，在发送瞬间离屏截取实时画面并自动切换精简提示词
        want_shot = bool(payload.get("attach_screenshot", cfg.get("ai_default_screenshot", False)))
        if want_shot and not attach:
            cap_req = {
                "target": surface,
                "mode": "ui" if surface == "workbench" else str(payload.get("screenshot_mode") or "auto"),
                "page_id": str((ui_state or {}).get("page_id") or ""),
                "item_id": str((ui_state or {}).get("selected_item_id") or ""),
                "mirror_client": str((ui_state or {}).get("client_id") or ""),
                "with_elements": True,
            }
            cap_res = self.perform_capture(cap_req)
            if cap_res.get("ok") and cap_res.get("path"):
                attach.append(cap_res["path"])
                attach_elements_path = str(cap_res.get("elements_path") or "")

        frozen_ctx = self._collect_frozen_context(surface, ui_state=ui_state)
        hub_url = f"http://127.0.0.1:{self.port}"
        review_port = int(payload.get("review_port") or 8904)
        review_url = f"http://127.0.0.1:{review_port}"

        # 注意：用户消息本身不提前脱敏，允许用户把要配置的 API Key/密码直接交给本地 Agent 导入；
        # 系统快照与所有落盘日志/SSE/响应均会严格脱敏！
        full_prompt = raw_prompt if raw_prompt else agent_providers.build_computer_use_prompt(
            user_message=user_msg,
            surface=surface,
            root=self.root,
            hub_url=hub_url,
            review_url=review_url,
            context_snapshot=frozen_ctx,
            attached_images=attach,
            attached_elements_path=attach_elements_path,
            mode=mode,
        )

        res = self.ai_manager.submit_turn(
            chat_id=chat_id,
            surface=surface,
            provider=pref,
            mode=mode,
            user_message=user_msg,
            full_prompt=full_prompt,
            session_id=session_id,
            attach=attach,
        )
        if not res.get("ok") and not res.get("headless"):
            # 无任何可用本地 CLI Agent 时，回退脱敏剪贴板
            safe_prompt = agent_providers.scrub_text(full_prompt, agent_providers.extract_inline_secrets(user_msg))
            fallback = core.launch_opencode(self.root, safe_prompt, batches_root=self.batches_root)
            rl.append_cli_log(
                self.batches_root,
                command="ai.fallback",
                source="ai",
                actor="gui",
                ok=True,
                message=fallback.get("message") or "",
                detail={"provider": "opencode" if fallback.get("launched") else "clipboard"},
            )
            self.bus.publish({"source": "ai", "step": "agent", "status": "done", "message": fallback.get("message") or "诊断提示词已复制"})
            return {**fallback, "provider": "opencode" if fallback.get("launched") else "clipboard", "headless": False}

        return {**res, "attached_screenshot": attach[0] if attach else ""}


    def stop_ai_helper(self, chat_id: str = "") -> dict:
        return self.ai_manager.stop_session(chat_id)
