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
from engine.paths import ensure_training_db_layout, resolve_training_db_dir


def _opt_int(payload: dict, key: str) -> int | None:
    val = payload.get(key)
    if val is None or val == "":
        return None
    return int(val)


def _opt_float(payload: dict, *keys: str) -> float | None:
    for k in keys:
        val = payload.get(k)
        if val is not None and val != "":
            return float(val)
    return None


class WorkbenchTrainAiMixin:
    def _parse_training_payload(self, payload: dict) -> tuple[dict | None, str]:
        task = str(payload.get("task") or "").strip()
        if task not in train_bridge.ALL_TASKS:
            return None, f"不支持的训练模块：{task}"
        train_mode = str(payload.get("train_mode") or train_bridge.DEFAULT_TRAIN_MODE).strip().lower()
        if task in train_bridge.YOLO_TASKS:
            if train_mode not in train_bridge.TRAIN_MODES:
                return None, f"不支持的训练模式：{train_mode}，可选 {' / '.join(train_bridge.TRAIN_MODES)}"
        else:
            if train_mode == "coco_retrain":
                return None, "涂卡 CNN 不支持 COCO 全量重训模式，请使用 finetune 微调模式"
            if train_mode != "finetune":
                return None, f"不支持的训练模式：{train_mode}"

        try:
            flipud_val = _opt_float(payload, "flipud")
            if flipud_val is not None and abs(flipud_val) > 1e-9:
                return None, "试卷版面训练禁止开启上下翻转（flipud 必须为 0）"
            epochs = _opt_int(payload, "epochs")
            imgsz = _opt_int(payload, "imgsz")
            batch = _opt_int(payload, "batch")
            lr = _opt_float(payload, "lr", "lr0")
            freeze = _opt_int(payload, "freeze")
            patience = _opt_int(payload, "patience")
            scale = _opt_float(payload, "scale")
            translate = _opt_float(payload, "translate")
            degrees = _opt_float(payload, "degrees")
            fliplr = _opt_float(payload, "fliplr")
            replay_ratio = _opt_float(payload, "replay_ratio")
            replay_max_old = _opt_int(payload, "replay_max_old")
            new_sample_repeat = _opt_int(payload, "new_sample_repeat")
        except (TypeError, ValueError) as exc:
            return None, f"训练参数格式非法：{exc}"

        raw_replay_enabled = payload.get("replay_enabled")
        replay_enabled = None if (raw_replay_enabled is None or raw_replay_enabled == "") else bool(raw_replay_enabled)
        device = str(payload.get("device") or "").strip() or None
        purpose = train_bridge._sanitize_purpose(str(payload.get("purpose") or ("COCO全量重训" if train_mode == "coco_retrain" else "工作台微调")))
        return {
            "task": task,
            "train_mode": train_mode,
            "purpose": purpose,
            "epochs": epochs,
            "imgsz": imgsz,
            "batch": batch,
            "device": device,
            "lr": lr,
            "freeze": freeze,
            "patience": patience,
            "scale": scale,
            "translate": translate,
            "degrees": degrees,
            "fliplr": fliplr,
            "replay_enabled": replay_enabled,
            "replay_ratio": replay_ratio,
            "replay_max_old": replay_max_old,
            "new_sample_repeat": new_sample_repeat,
            "skip_dual_eval": bool(payload.get("skip_dual_eval", False)),
        }, ""

    def _build_train_bridge_cmd(
        self,
        parsed: dict,
        run_name: str,
        eff_device: str,
        eff_batch: int,
        eff_imgsz: int,
        data_root: Path | None = None,
    ) -> list[str]:
        cmd = [
            sys.executable, "-B", str(HERE / "train_bridge.py"), "run-train",
            "--task", parsed["task"],
            "--train-mode", parsed["train_mode"],
            "--run", run_name,
            "--purpose", parsed["purpose"],
            "--batch", str(eff_batch),
            "--device", eff_device,
        ]
        if data_root is not None:
            cmd += ["--data-root", str(data_root)]
        if parsed["epochs"] is not None:
            cmd += ["--epochs", str(parsed["epochs"])]
        if parsed["lr"] is not None:
            cmd += ["--lr", str(parsed["lr"])]
        if parsed["task"] in train_bridge.YOLO_TASKS:
            if eff_imgsz > 0:
                cmd += ["--imgsz", str(eff_imgsz)]
            if parsed["freeze"] is not None:
                cmd += ["--freeze", str(parsed["freeze"])]
            if parsed["patience"] is not None:
                cmd += ["--patience", str(parsed["patience"])]
            if parsed["scale"] is not None:
                cmd += ["--scale", str(parsed["scale"])]
            if parsed["translate"] is not None:
                cmd += ["--translate", str(parsed["translate"])]
            if parsed["degrees"] is not None:
                cmd += ["--degrees", str(parsed["degrees"])]
            if parsed["fliplr"] is not None:
                cmd += ["--fliplr", str(parsed["fliplr"])]
            if parsed["replay_enabled"] is False:
                cmd.append("--no-replay")
            if parsed["replay_ratio"] is not None:
                cmd += ["--replay-ratio", str(parsed["replay_ratio"])]
            if parsed["replay_max_old"] is not None:
                cmd += ["--replay-max-old", str(parsed["replay_max_old"])]
            if parsed["new_sample_repeat"] is not None:
                cmd += ["--new-sample-repeat", str(parsed["new_sample_repeat"])]
            if parsed["skip_dual_eval"]:
                cmd.append("--skip-dual-eval")
        return cmd

    def preview_training_strategy(self, payload: dict) -> dict:
        parsed, err = self._parse_training_payload(payload or {})
        if err or parsed is None:
            return {"ok": False, "error": err}
        try:
            return train_bridge.plan_training_preview(
                parsed["task"],
                root=self.root,
                batches_root=self.batches_root,
                train_mode=parsed["train_mode"],
                epochs=parsed["epochs"],
                lr=parsed["lr"],
                freeze=parsed["freeze"],
                patience=parsed["patience"],
                scale=parsed["scale"],
                translate=parsed["translate"],
                degrees=parsed["degrees"],
                fliplr=parsed["fliplr"],
                replay_enabled=parsed["replay_enabled"],
                replay_ratio=parsed["replay_ratio"],
                replay_max_old=parsed["replay_max_old"],
                new_sample_repeat=parsed["new_sample_repeat"],
                device=parsed["device"],
                batch=parsed["batch"],
                imgsz=parsed["imgsz"],
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def start_training(self, payload: dict) -> dict:
        parsed, err = self._parse_training_payload(payload or {})
        if err or parsed is None:
            return {"ok": False, "error": err}
        task = parsed["task"]
        meta = train_bridge.TASK_META[task]
        preview = self.preview_training_strategy(payload or {})
        if not preview.get("ok"):
            return preview
        strategy = preview["strategy"]
        hp = strategy.get("hyperparams") or {}
        eff_epochs = int(hp.get("epochs") or meta["default_epochs"])
        eff_device = str(preview["effective_device"])
        eff_batch = int(preview["effective_batch"])
        eff_imgsz = int(preview["effective_imgsz"])

        from datetime import datetime
        run_name = f"{task}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{parsed['purpose']}"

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
                "train_mode": parsed["train_mode"],
                "effective_train_mode": strategy.get("effective_train_mode") or parsed["train_mode"],
                "regime": strategy.get("regime") or "",
                "cold_start_fallback": bool(strategy.get("cold_start_fallback", False)),
                "fallback_reason": strategy.get("fallback_reason") or "",
                "strategy": strategy,
                "epochs": eff_epochs,
                "completed_epochs": 0,
                "metrics": {},
                "dual_val": None,
                "logs": [f"[{core.now_str()}] 启动 {meta['name']} 训练：{run_name}（{strategy.get('summary') or parsed['train_mode']}，device={eff_device}, batch={eff_batch}）"],
                "status": "running",
                "returncode": None,
            }

        data_root = resolve_training_db_dir(root_dir=self.root, batches_root=self.batches_root)
        ensure_training_db_layout(data_root, tasks=(task,))
        cmd = self._build_train_bridge_cmd(parsed, run_name, eff_device, eff_batch, eff_imgsz, data_root=data_root)

        def worker():
            run_dir = self.root / "train" / run_name
            self.bus.publish({"source": "gui", "step": "train", "status": "running", "message": f"开始训练 {meta['name']} ({run_name})..."})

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
                run_summary = train_bridge.read_run_summary(run_dir)
                with self._lock:
                    was_stopped = self.train_job.get("status") == "stopped"
                    self._train_proc = None
                    self.train_job["running"] = False
                    self.train_job["returncode"] = rc
                    if metrics:
                        self.train_job["metrics"] = metrics
                        self.train_job["completed_epochs"] = int(metrics.get("completed_epochs") or 0)
                    if isinstance(run_summary.get("dual_val"), dict):
                        self.train_job["dual_val"] = run_summary["dual_val"]
                    if isinstance(run_summary.get("strategy"), dict):
                        self.train_job["strategy"] = run_summary["strategy"]
                        self.train_job["effective_train_mode"] = run_summary["strategy"].get("effective_train_mode") or self.train_job["effective_train_mode"]
                        self.train_job["regime"] = run_summary["strategy"].get("regime") or self.train_job["regime"]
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
        return {
            "ok": True,
            "run": run_name,
            "task": task,
            "train_mode": parsed["train_mode"],
            "effective_train_mode": strategy.get("effective_train_mode") or parsed["train_mode"],
            "regime": strategy.get("regime") or "",
            "cold_start_fallback": bool(strategy.get("cold_start_fallback", False)),
            "fallback_reason": strategy.get("fallback_reason") or "",
            "strategy": strategy,
        }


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


    def prelabel_job_snapshot(self) -> dict:
        with self._lock:
            snap = dict(self.prelabel_job)
            snap["logs"] = list(self.prelabel_job.get("logs") or [])
            snap["errors"] = list(self.prelabel_job.get("errors") or [])
            return snap


    def prepare_m4_crops(self, payload: dict | None = None) -> dict:
        payload = payload or {}
        from training import vlm_prelabel  # noqa: E402
        limit = max(0, int(payload.get("limit") or 0))
        only_rev = not bool(payload.get("include_unreviewed", False))
        data_root = resolve_training_db_dir(root_dir=self.root, batches_root=self.batches_root)
        res = vlm_prelabel.prepare_m4_crops_from_m3(
            root=self.root,
            data_root=data_root,
            limit=limit,
            only_reviewed=only_rev,
        )
        if res.get("ok"):
            self.bus.publish({"source": "gui", "step": "prelabel", "status": "done", "message": res.get("message", "")})
        return res


    def start_prelabel(self, payload: dict) -> dict:
        from training import vlm_prelabel  # noqa: E402
        task = str(payload.get("task") or "m4").strip().lower()
        if task not in ("m1", "m2", "m3", "m4"):
            return {"ok": False, "error": f"不支持的预标注模块：{task}"}
        engine = str(payload.get("engine") or "auto").strip().lower()
        eff_engine = vlm_prelabel.default_engine_for_task(task) if engine == "auto" else engine
        if eff_engine not in ("vlm_api", "yolo"):
            return {"ok": False, "error": f"不支持的预标注引擎：{eff_engine}"}
        if eff_engine == "vlm_api" and task not in ("m3", "m4"):
            return {"ok": False, "error": "M1/M2 已具备高准确率本地 YOLO，请使用本地 YOLO 预标注"}

        limit = max(0, int(payload.get("limit") or 0))
        max_cost = max(0.0, float(payload.get("max_cost_cny") or 0.0))
        overwrite = bool(payload.get("overwrite", False))
        m3_mode = str(payload.get("m3_mode") or "block_only").strip()
        if m3_mode not in ("block_only", "block_and_num"):
            m3_mode = "block_only"
        use_grid = payload.get("use_grid")
        if use_grid is not None:
            use_grid = bool(use_grid)
        prepare_m4 = bool(payload.get("prepare_m4", False)) and task == "m4"
        concurrency = max(1, min(12, int(payload.get("concurrency") or (core.get_infer_settings(self.batches_root).get("api_concurrency") or 4))))
        req_profile = str(payload.get("vlm_profile") or "").strip() or None
        frozen_vlm = None
        vlm_summary = None
        if eff_engine == "vlm_api":
            try:
                frozen_vlm, vlm_summary = self._resolve_frozen_vlm(req_profile)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if not frozen_vlm.get("api_key"):
                return {"ok": False, "error": f"档案「{vlm_summary['label']}」尚未配置视觉大模型 API Key，请先在工作台顶栏「API」配置"}

        with self._lock:
            if self.prelabel_job.get("running"):
                return {"ok": False, "error": f"已有预标注任务正在运行（{self.prelabel_job.get('task')}），请等待或先停止"}
            if self.train_job.get("running"):
                return {"ok": False, "error": f"正在训练 {self.train_job.get('task')}，请先等待训练结束或停止"}
            self._prelabel_cancel.clear()
            self.prelabel_job = {
                "running": True,
                "task": task,
                "engine": eff_engine,
                "vlm_profile": vlm_summary,
                "total": 0,
                "done": 0,
                "succeeded": 0,
                "failed": 0,
                "total_boxes": 0,
                "cost_cny": 0.0,
                "max_cost_cny": max_cost,
                "stopped_by": "",
                "status": "running",
                "message": f"正在准备 {task.upper()}（{eff_engine}）预标注任务...",
                "logs": [f"[{core.now_str()}] 启动 {task.upper()} 预标注（引擎={eff_engine}" + (f", 锁定模型={vlm_summary['label']}/{vlm_summary['model']}" if vlm_summary else "") + f", 上限={limit or '不限'}, 预算=¥{max_cost:.2f}）"],
                "errors": [],
            }

        def _on_prog(info: dict) -> None:
            with self._lock:
                self.prelabel_job.update({
                    "total": int(info.get("total") or 0),
                    "done": int(info.get("done") or 0),
                    "succeeded": int(info.get("succeeded") or 0),
                    "failed": int(info.get("failed") or 0),
                    "total_boxes": int(info.get("total_boxes") or 0),
                    "cost_cny": float(info.get("cost_cny") or 0.0),
                    "stopped_by": str(info.get("stopped_by") or ""),
                    "message": (
                        f"进度 {info.get('done', 0)}/{info.get('total', 0)} 张 · "
                        f"出框 {info.get('total_boxes', 0)} 个 · 花费 ¥{float(info.get('cost_cny') or 0.0):.4f}"
                    ),
                })

        def _worker() -> None:
            try:
                data_root = resolve_training_db_dir(root_dir=self.root, batches_root=self.batches_root)
                if prepare_m4:
                    prep = vlm_prelabel.prepare_m4_crops_from_m3(root=self.root, data_root=data_root, limit=0, only_reviewed=True)
                    with self._lock:
                        self.prelabel_job["logs"].append(f"[{core.now_str()}] {prep.get('message') or 'M4 切图完成'}")
                res = vlm_prelabel.run_prelabel(
                    task,
                    root=self.root,
                    data_root=data_root,
                    engine=eff_engine,
                    overwrite_pred=overwrite,
                    limit=limit,
                    max_cost_cny=max_cost,
                    m3_mode=m3_mode,
                    use_grid=use_grid,
                    concurrency=concurrency,
                    progress_cb=_on_prog,
                    cancel_event=self._prelabel_cancel,
                    vlm_cfg=frozen_vlm,
                )
                ok_flag = bool(res.get("ok"))
                msg = str(res.get("message") or res.get("error") or "")
                with self._lock:
                    self.prelabel_job.update({
                        "running": False,
                        "total": int(res.get("total") or 0),
                        "done": int(res.get("done") or 0),
                        "succeeded": int(res.get("succeeded") or 0),
                        "failed": int(res.get("failed") or 0),
                        "total_boxes": int(res.get("total_boxes") or 0),
                        "cost_cny": float(res.get("cost_cny") or 0.0),
                        "stopped_by": str(res.get("stopped_by") or ""),
                        "status": "done" if ok_flag else "error",
                        "message": msg,
                        "errors": list(res.get("errors") or [])[:20],
                    })
                    self.prelabel_job["logs"].append(f"[{core.now_str()}] {msg}")
                    self.prelabel_job["logs"] = self.prelabel_job["logs"][-80:]
                self.bus.publish({"source": "gui", "step": "prelabel", "status": "done" if ok_flag else "error", "message": msg})
            except Exception as exc:
                msg = f"预标注异常：{exc}"
                with self._lock:
                    self.prelabel_job.update({"running": False, "status": "error", "message": msg})
                    self.prelabel_job["logs"].append(f"[{core.now_str()}] {msg}")
                self.bus.publish({"source": "gui", "step": "prelabel", "status": "error", "message": msg})

        threading.Thread(target=_worker, daemon=True, name=f"prelabel-{task}").start()
        return {"ok": True, "task": task, "engine": eff_engine}


    def stop_prelabel(self) -> dict:
        with self._lock:
            if not self.prelabel_job.get("running"):
                return {"ok": True, "message": "当前没有正在运行的预标注任务"}
            self._prelabel_cancel.set()
            self.prelabel_job["message"] = "正在停止预标注（已完成的图会保留进度）..."
            self.prelabel_job["logs"].append(f"[{core.now_str()}] 收到停止指令，正在安全收尾...")
        return {"ok": True, "message": "已发送停止指令，当前图片完成后立即停止"}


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
