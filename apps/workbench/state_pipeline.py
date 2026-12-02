# -*- coding: utf-8 -*-
"""工作台识别流水线、失败重试、性能测速与运行统计 Mixin。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from apps.workbench import core
from apps.workbench.state_services import _load_run_log_mod


class WorkbenchPipelineMixin:
    def _read_run_stats(self, rec_dir: Path) -> dict | None:
        """读取识别目录的 results.json 摘要（用于结果级健康判定与架构图各节点统计）。"""
        data = core.read_json(rec_dir / "results.json")
        if not isinstance(data, dict):
            return None
        pages = data.get("pages") or []
        grids = data.get("grids") or []
        stats = dict(data.get("stats") or {})
        if "pages" not in stats:
            stats["pages"] = len(pages)
        if "pages_total" not in stats:
            stats["pages_total"] = len(pages)
        if "page_failures" not in stats:
            stats["page_failures"] = sum(bool(p.get("error")) for p in pages)
        if "grids" not in stats:
            stats["grids"] = len(grids)

        # 若历史批次或旧 results.json 缺少分阶段节点统计，则按页面 boxes/items 精确反推
        if "m1_boxes" not in stats or "choice_items" not in stats or "m2_ocr_done" not in stats:
            orient_done = sum(1 for p in pages if not p.get("error"))
            m1_boxes = m1_choice = m1_fill = m1_identity = 0
            m2_boxes = m3_boxes = m2_ocr = m2_cnn = m3_ocr = 0
            choice_items = fill_items = identity_items = 0
            for p in pages:
                if p.get("error"):
                    continue
                sc = p.get("stage_counts") if isinstance(p.get("stage_counts"), dict) else None
                boxes = p.get("boxes") or []
                items = p.get("items") or []
                if sc:
                    m1_boxes += int(sc.get("m1") or 0)
                    m1_choice += int(sc.get("m1_choice") or sum(1 for b in boxes if b.get("cls") == 1))
                    m1_fill += int(sc.get("m1_fill") or sum(1 for b in boxes if b.get("cls") == 4))
                    m1_identity += int(sc.get("m1_identity") or sum(1 for b in boxes if b.get("cls") == 0))
                    m2_boxes += int(sc.get("m2") or 0)
                    m3_boxes += int(sc.get("m3") or 0)
                else:
                    for b in boxes:
                        cls = b.get("cls")
                        st = b.get("stage")
                        if cls in (0, 1, 4) or st == "m1":
                            m1_boxes += 1
                            if cls == 1:
                                m1_choice += 1
                            elif cls == 4:
                                m1_fill += 1
                            elif cls == 0:
                                m1_identity += 1
                        elif cls in (2, 3) or st == "m2":
                            m2_boxes += 1
                        elif cls in (5, 6) or st == "m3":
                            m3_boxes += 1
                p_choices = [it for it in items if it.get("kind") == "choice"]
                p_fills = [it for it in items if it.get("kind") == "fill"]
                p_ids = [it for it in items if it.get("kind") == "identity"]
                choice_items += len(p_choices)
                fill_items += len(p_fills)
                identity_items += len(p_ids)
                if sc and "m2_ocr" in sc:
                    m2_ocr += int(sc.get("m2_ocr") or 0)
                    m2_cnn += int(sc.get("m2_cnn") or 0)
                    m3_ocr += int(sc.get("m3_ocr") or 0)
                else:
                    m2_ocr += len(p_choices)
                    m2_cnn += len(p_choices)
                    m3_ocr += sum(1 for it in p_fills if it.get("number") is not None or it.get("number_detail"))

            stats.setdefault("orient_done", orient_done)
            stats.setdefault("m1_pages_done", orient_done)
            stats.setdefault("m1_boxes", m1_boxes)
            stats.setdefault("m1_choice_zones", m1_choice)
            stats.setdefault("m1_fill_zones", m1_fill)
            stats.setdefault("m1_identity_zones", m1_identity)
            stats.setdefault("m2_zones_yolo_done", m1_choice)
            stats.setdefault("m2_zones_done", m1_choice)
            stats.setdefault("m2_boxes", m2_boxes)
            stats.setdefault("m2_ocr_done", m2_ocr)
            stats.setdefault("m2_cnn_done", m2_cnn)
            stats.setdefault("m3_zones_yolo_done", m1_fill)
            stats.setdefault("m3_zones_done", m1_fill)
            stats.setdefault("m3_boxes", m3_boxes)
            stats.setdefault("m3_ocr_done", m3_ocr)
            stats.setdefault("ocr_numbers", m2_ocr + m3_ocr)
            stats.setdefault("choice_items", choice_items)
            stats.setdefault("fill_items", fill_items)
            stats.setdefault("identity_items", identity_items)
            stats.setdefault("tiles_queued", fill_items + identity_items)

        is_detect_only = bool(stats.get("detect_only"))
        failed_items = 0 if is_detect_only else sum(
            1
            for p in pages
            for it in (p.get("items") or [])
            if it.get("kind") in ("fill", "identity")
            and it.get("status") in ("调用失败", "结构异常", "等待视觉转录", "等待豆包")
        )
        model_id = str(data.get("model") or "")
        provider_id = str(data.get("provider") or "")
        return {
            "status": str(data.get("status") or ""),
            "model": model_id,
            "returned_model": data.get("returned_model"),
            "provider": provider_id,
            "provider_label": str(data.get("provider_label") or ""),
            "settings": data.get("settings") or {},
            "stats": stats,
            "api_cost": self._estimate_api_cost(model_id, stats, provider=provider_id),
            "failed_items": failed_items,
            "has_error_log": (rec_dir / "logs" / "errors.log").is_file(),
        }


    def start_pipeline(
        self,
        batch_id: str | None = None,
        source: str = "gui",
        mode: str = "auto",
        only_missing: bool = False,
        vlm_profile: str | None = None,
    ) -> dict:
        diag_mod = core._load_diag_module(self.root)
        app_cfg = core._load_app_config_module(self.root)
        src = source if source in ("gui", "cli", "ai") else "gui"
        work_mode = core.get_work_mode(self.batches_root)
        req_mode = str(mode or "auto").strip().lower()
        if req_mode not in ("auto", "detect_only", "full", "transcribe_only"):
            req_mode = "auto"
        if req_mode == "auto":
            eff_mode = "detect_only" if work_mode == "iteration" else "full"
        else:
            eff_mode = req_mode

        req_profile = str(vlm_profile or "").strip() or None
        try:
            frozen_vlm, vlm_summary = self._resolve_frozen_vlm(req_profile)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        with self._lock:
            if self.pipeline_job["running"]:
                return {"ok": False, "error": "已有自动识别任务正在运行，请等待完成"}
            if self.train_job["running"]:
                return {"ok": False, "error": "当前正在执行模型微调训练，请等训练结束或先停止后再启动识别"}
            if self.benchmark_job["running"]:
                return {"ok": False, "error": "当前正在执行本机测速，请等几秒测速结束后再启动识别"}
            active = core.set_active_batch(batch_id, self.batches_root) if batch_id else core.get_active_batch(self.batches_root)
            if not active:
                return {"ok": False, "error": "请先导入一批试卷照片"}
            if eff_mode == "transcribe_only" and not (Path(active["recognize_dir"]) / "results.json").is_file():
                return {"ok": False, "error": "当前批次尚未完成本地 YOLO 检测（缺少 results.json），请先执行本地识别"}
            lease_res = core.acquire_pipeline_lease(
                "transcribe" if eff_mode == "transcribe_only" else "recognize",
                active["batch_id"],
                owner=f"hub:{src}",
                batches_root=self.batches_root,
            )
            if not lease_res.get("ok"):
                return {"ok": False, "error": lease_res.get("error") or "已有任务运行中"}
            lease_token = str(lease_res["lease"]["token"])
            self._pipeline_lease_token = lease_token
            # 原子占位，防止双击在 3 秒深度环境检查窗口内拉起双份识别进程，同时锁定本次 VLM 模型档案
            self.pipeline_job.update({
                "running": True,
                "kind": "transcribe" if eff_mode == "transcribe_only" else "recognize",
                "mode": eff_mode,
                "batch_id": active["batch_id"],
                "source": src,
                "vlm_profile": vlm_summary,
                "status": "checking",
                "error_report": None,
            })

        def _abort_lease():
            core.release_pipeline_lease(lease_token, self.batches_root)
            with self._lock:
                if self._pipeline_lease_token == lease_token:
                    self._pipeline_lease_token = ""

        # 启动前强校验：依赖（含真实 import）、模型权重；仅在需要调用视觉 API 时强校验 API Key
        need_api_key = eff_mode in ("full", "transcribe_only")
        try:
            rep = core.check_environment(self.root, self.batches_root, deep=True)
        except Exception as exc:
            diag = diag_mod.diagnose_exception(exc, default_module="启动前环境校验")
            _abort_lease()
            with self._lock:
                self.pipeline_job.update({"running": False, "status": "error", "error_report": diag})
            return {"ok": False, "error": diag["reason"], "diagnostic": diag}
        self.last_check = rep
        if not rep.get("ok") and eff_mode != "transcribe_only":
            first_err = next((x for x in rep.get("items", []) if x.get("severity") == "error"), None)
            err_mod = (first_err or {}).get("module") or "运行环境"
            err_reason = (first_err or {}).get("detail") or "存在缺失的依赖库或模型权重"
            err_fix = (first_err or {}).get("fix") or "请回到「第 1 步：运行环境」一键修复。"
            err_report = {
                "module": err_mod,
                "title": f"环境未就绪：{err_mod}存在缺失",
                "reason": err_reason,
                "fix": err_fix,
                "exit_code": diag_mod.EXIT_WEIGHTS_MISSING if (first_err or {}).get("category") == "weights" else diag_mod.EXIT_ENV_MISSING,
            }
            _abort_lease()
            with self._lock:
                self.pipeline_job.update({
                    "running": False,
                    "batch_id": active["batch_id"],
                    "status": "error",
                    "returncode": err_report["exit_code"],
                    "exit_info": diag_mod.describe_exit_code(err_report["exit_code"]),
                    "error_report": err_report,
                })
            return {
                "ok": False,
                "error": f"【{err_mod}】{err_reason}。修复建议：{err_fix}",
                "diagnostic": err_report,
            }
        if need_api_key and not frozen_vlm.get("api_key"):
            reason = (
                f"config.json 中档案「{vlm_summary['label']}」的 API Key 仍是模板占位文字（your_...），未配置真实密钥。"
                if frozen_vlm.get("placeholder_detected")
                else f"档案「{vlm_summary['label']}」尚未配置视觉大模型 API Key，无法转录填空题和姓名学号。"
            )
            err_report = {
                "module": "视觉大模型 API 配置",
                "title": "请先配置有效的视觉大模型 API Key",
                "reason": reason,
                "fix": "请点击右上角「API」，选择服务商档案、填入真实密钥并点击「测试连通性」通过后再启动识别。",
                "exit_code": diag_mod.EXIT_API_CONFIG_ERROR,
            }
            _abort_lease()
            with self._lock:
                self.pipeline_job.update({
                    "running": False,
                    "batch_id": active["batch_id"],
                    "status": "error",
                    "returncode": diag_mod.EXIT_API_CONFIG_ERROR,
                    "exit_info": diag_mod.describe_exit_code(diag_mod.EXIT_API_CONFIG_ERROR),
                    "error_report": err_report,
                })
            return {
                "ok": False,
                "error": f"【视觉大模型 API】{reason} 请先点击右上角「API」配置。",
                "diagnostic": err_report,
            }

        infer_cfg = core.get_infer_settings(self.batches_root)
        mode_desc = (
            "纯本地 YOLO 检测 + 版面聚类（¥0，不调 API）"
            if eff_mode == "detect_only"
            else ("手写识字 API（仅以最新 M3 框为输入）" if eff_mode == "transcribe_only" else "完整识别 + 手写转录")
        )
        vlm_log_line = (
            f"锁定视觉模型：{vlm_summary['label']} ({vlm_summary['model']})"
            if need_api_key else "纯本地检测（不调用视觉 API）"
        )
        with self._lock:
            self.pipeline_job = {
                "running": True,
                "kind": "transcribe" if eff_mode == "transcribe_only" else "recognize",
                "mode": eff_mode,
                "batch_id": active["batch_id"],
                "vlm_profile": vlm_summary,
                "logs": [
                    f"[{core.now_str()}] 启动流水线：{active['batch_id']}（共 {active['total_images']} 张 · {mode_desc}）",
                    f"[{core.now_str()}] {vlm_log_line} | 设备：{rep.get('effective_device_label')} | Batch：{infer_cfg['yolo_batch'] or '自动'} | 线程：{infer_cfg['cpu_workers'] or '自动'} | API 并发：{infer_cfg['api_concurrency']}",
                ],
                "status": "running",
                "returncode": None,
                "exit_info": None,
                "progress": {
                    "stage": "准备模型与环境",
                    "message": f"正在初始化检测模型（{rep.get('effective_device_label')}）...",
                    "pages_done": 0,
                    "pages_total": int(active.get("total_images") or 0),
                    "page_failures": 0,
                    "orient_done": 0,
                    "m1_pages_done": 0,
                    "m1_boxes": 0,
                    "m1_choice_zones": 0,
                    "m1_fill_zones": 0,
                    "m1_identity_zones": 0,
                    "m2_zones_yolo_done": 0,
                    "m2_zones_done": 0,
                    "m2_boxes": 0,
                    "m2_ocr_done": 0,
                    "m2_cnn_done": 0,
                    "m3_zones_yolo_done": 0,
                    "m3_zones_done": 0,
                    "m3_boxes": 0,
                    "m3_ocr_done": 0,
                    "ocr_numbers": 0,
                    "choice_items": 0,
                    "fill_items": 0,
                    "identity_items": 0,
                    "tiles_queued": 0,
                    "grids_total": 0,
                    "api_done": 0,
                    "api_success": 0,
                    "api_failures": 0,
                    "api_inflight": 0,
                    "items_with_transcription": 0,
                    "device": rep.get("effective_device") or "auto",
                    "device_label": rep.get("effective_device_label") or "",
                    "elapsed_seconds": 0.0,
                    "pages_per_min": 0.0,
                    "eta_seconds": None,
                },
                "error_report": None,
                "result_summary": None,
            }

        def worker():
            self.bus.publish({
                "source": src,
                "step": "recognize",
                "status": "running",
                "mode": eff_mode,
                "vlm_lock": self.get_vlm_lock_status(),
                "message": f"正在执行：{mode_desc}（{active['batch_id']}，共 {active['total_images']} 张）...",
            })
            cmd = [
                sys.executable,
                "-B",
                str(self.root / "engine" / "run.py"),
                "--recognize",
                "--out", active["recognize_dir"],
                "--concurrency", str(infer_cfg["api_concurrency"]),
            ]
            if eff_mode == "transcribe_only":
                cmd.append("--transcribe-from-results")
                if only_missing:
                    cmd.append("--only-missing")
            else:
                cmd += [
                    "--input", active.get("source_manifest") or active["images_dir"],
                    "--device", str(infer_cfg["infer_device"]),
                    "--yolo-batch", str(infer_cfg["yolo_batch"]),
                    "--workers", str(infer_cfg["cpu_workers"]),
                ]
                if eff_mode == "detect_only":
                    cmd.append("--detect-only")
            if infer_cfg.get("memory_crops"):
                cmd.append("--memory-crops")
            if infer_cfg.get("filter_unmatched_m3"):
                cmd.append("--filter-unmatched-m3")
            batch_schema = core.batch_root_dir(active) / "exam_schema.json"
            if batch_schema.is_file():
                cmd += ["--schema", str(batch_schema)]
            if vlm_summary.get("id"):
                cmd += ["--vlm-profile", str(vlm_summary["id"])]
            creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            last_sse_ts = 0.0
            last_error_diag = None
            raw_tail: list[str] = []
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(self.root),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=app_cfg.freeze_vlm_env(frozen_vlm, self._utf8_env()),
                    creationflags=creation,
                )
                with self._lock:
                    self._pipeline_proc = proc
                assert proc.stdout is not None
                last_stage_sent = ""
                for line in proc.stdout:
                    text = line.rstrip()
                    if not text:
                        continue
                    # 过滤 ultralytics 已知无害提示，避免挤爆技术日志
                    if "deprecated" in text.lower() and "quantize" in text.lower():
                        continue
                    parsed = None
                    if text.startswith("{") and text.endswith("}"):
                        try:
                            parsed = json.loads(text)
                        except Exception:
                            parsed = None

                    now_m = time.monotonic()
                    if isinstance(parsed, dict) and parsed.get("event") == "progress":
                        stage = str(parsed.get("stage") or "识别中")
                        msg = str(parsed.get("message") or "")
                        if parsed.get("model"):
                            parsed["api_cost"] = self._estimate_api_cost(
                                str(parsed.get("model") or ""),
                                parsed,
                                provider=str(parsed.get("provider") or ""),
                            )
                        if parsed.get("recent_error"):
                            last_error_diag = parsed["recent_error"]
                        with self._lock:
                            self.pipeline_job["progress"] = parsed
                            if last_error_diag:
                                self.pipeline_job["error_report"] = last_error_diag
                            if msg:
                                self.pipeline_job["logs"].append(f"[{stage}] {msg}")
                                if len(self.pipeline_job["logs"]) > 200:
                                    self.pipeline_job["logs"] = self.pipeline_job["logs"][-200:]
                        if stage != last_stage_sent or (now_m - last_sse_ts) >= 0.35:
                            last_sse_ts = now_m
                            last_stage_sent = stage
                            p_done = parsed.get("pages_done", 0)
                            p_tot = parsed.get("pages_total", 0)
                            a_ok = parsed.get("api_success", 0)
                            a_tot = parsed.get("grids_total", 0)
                            self.bus.publish({
                                "source": "gui",
                                "step": "recognize",
                                "status": "running",
                                "batch_id": active["batch_id"],
                                "progress": parsed,
                                "message": f"{stage} · 已检测 {p_done}/{p_tot} 页 · 拼图转录 {a_ok}/{a_tot}",
                            })
                    elif isinstance(parsed, dict) and parsed.get("event") == "memory_preflight":
                        plan = parsed.get("plan") or {}
                        with self._lock:
                            self.last_memory_plan = plan
                            self.pipeline_job["memory_preflight"] = plan
                            self.pipeline_job["logs"].append(f"[内存预检] {plan.get('reason') or ''}")
                        self.bus.publish({
                            "source": "gui",
                            "step": "recognize",
                            "status": "running",
                            "batch_id": active["batch_id"],
                            "memory_preflight": plan,
                            "message": f"内存预检：{plan.get('reason') or ''}",
                        })
                    elif isinstance(parsed, dict) and parsed.get("event") == "error":
                        diag = parsed.get("diagnostic") or {}
                        last_error_diag = diag
                        with self._lock:
                            self.pipeline_job["error_report"] = diag
                            self.pipeline_job["logs"].append(
                                f"[错误·{diag.get('module', '系统')}] {diag.get('title', '')}：{diag.get('reason', '')}（建议：{diag.get('fix', '')}）"
                            )
                    elif isinstance(parsed, dict) and parsed.get("event") == "summary":
                        if parsed.get("recent_error"):
                            last_error_diag = parsed["recent_error"]
                        with self._lock:
                            self.pipeline_job["logs"].append(f"[汇总] 状态：{parsed.get('status', '')}")
                    else:
                        raw_tail.append(text)
                        if len(raw_tail) > 40:
                            raw_tail = raw_tail[-40:]
                        with self._lock:
                            self.pipeline_job["logs"].append(text)
                            if len(self.pipeline_job["logs"]) > 200:
                                self.pipeline_job["logs"] = self.pipeline_job["logs"][-200:]

                rc = proc.wait()
                with self._lock:
                    was_stopped = self.pipeline_job.get("status") == "stopped"
                    self._pipeline_proc = None
                exit_info = diag_mod.describe_exit_code(rc)
                run_summary = self._read_run_stats(Path(active["recognize_dir"]))
                st = (run_summary or {}).get("stats") or {}
                pages_n = int(st.get("pages") or 0)
                page_fail = int(st.get("page_failures") or 0)
                api_fail = int(st.get("api_failures") or 0)
                failed_items = int((run_summary or {}).get("failed_items") or 0)
                all_failed = pages_n > 0 and page_fail >= pages_n

                if was_stopped:
                    final_status = "warn" if pages_n > 0 else "idle"
                    msg = f"自动识别已手动停止（已保全 {pages_n} 页进度，下次点击可断点续跑）。"
                elif rc != 0 or all_failed:
                    final_status = "error"
                    if last_error_diag is None:
                        tail_txt = "\n".join(raw_tail[-8:])
                        if tail_txt:
                            last_error_diag = diag_mod.diagnose_exception(tail_txt, default_module="自动识别流水线")
                        else:
                            last_error_diag = {
                                "module": "自动识别流水线",
                                "title": exit_info["title"],
                                "reason": exit_info["reason"],
                                "fix": exit_info["fix"],
                                "exit_code": rc,
                            }
                    msg = f"自动识别失败：{last_error_diag.get('title') or exit_info['title']}（退出码 {rc}：{exit_info['title']}）"
                elif eff_mode == "detect_only" and page_fail == 0:
                    final_status = "done"
                    cluster_note = ""
                    try:
                        from engine.layout_cluster import build_initial_routing_plan
                        plan = build_initial_routing_plan(
                            active["batch_id"],
                            Path(active["recognize_dir"]),
                            root=self.root,
                            preserve_existing=True,
                        )
                        cluster_note = f" · 自动聚类 {len(plan.get('clusters') or [])} 个版面簇"
                        if plan.get("outliers"):
                            cluster_note += f"（已隔离异常/空白 {sum(int(o.get('count') or 0) for o in plan['outliers'])} 页）"
                        self.bus.publish({
                            "source": src,
                            "step": "routing_plan",
                            "status": "ready",
                            "batch_id": active["batch_id"],
                            "plan": plan,
                            "message": f"版面自动聚类完成：{len(plan.get('clusters') or [])} 个主版面簇",
                        })
                    except Exception:
                        pass
                    msg = f"本地 YOLO 框检测完成（¥0，共 {pages_n} 页{cluster_note}）！可按需开启「API 标框蒸馏」或「手写识字 API」，也可直接进入人工审校。"
                elif page_fail > 0 or api_fail > 0 or failed_items > 0:
                    final_status = "warn"
                    parts = []
                    if page_fail > 0:
                        parts.append(f"{page_fail}/{pages_n} 页本地检测失败")
                    if failed_items > 0:
                        parts.append(f"{failed_items} 个手写题块尚未完成转录")
                    elif api_fail > 0:
                        parts.append(f"{api_fail} 个拼图调用失败")
                    msg = "自动识别已结束，但存在待补跑项：" + "，".join(parts) + "。可点击「补跑失败图块」仅重试失败项。"
                else:
                    final_status = "done"
                    if eff_mode == "transcribe_only":
                        msg = f"手写识字 API 全部完成（以当前最新 M3 框为输入，共转录 {st.get('items_with_transcription', 0)} 处）！现在可以进入「人工复审」核对结果。"
                    else:
                        msg = f"自动识别全部完成（共 {pages_n} 页，转录 {st.get('items_with_transcription', 0)} 处）！现在可以进入「人工复审」核对结果。"

                with self._lock:
                    self.pipeline_job["running"] = False
                    self.pipeline_job["returncode"] = rc
                    self.pipeline_job["exit_info"] = exit_info
                    self.pipeline_job["status"] = final_status
                    self.pipeline_job["result_summary"] = run_summary
                    if last_error_diag and not was_stopped:
                        self.pipeline_job["error_report"] = last_error_diag
                    self.pipeline_job["logs"].append(f"[结束] 退出码 {rc}（{exit_info['title']}）· {msg}")
                _abort_lease()
                self.bus.publish({"source": src, "step": "recognize", "status": final_status, "vlm_lock": self.get_vlm_lock_status(), "message": msg})
            except Exception as exc:
                diag = diag_mod.diagnose_exception(exc, default_module="工作台任务调度")
                with self._lock:
                    self._pipeline_proc = None
                    self.pipeline_job["running"] = False
                    self.pipeline_job["status"] = "error"
                    self.pipeline_job["returncode"] = diag.get("exit_code", 1)
                    self.pipeline_job["exit_info"] = diag_mod.describe_exit_code(diag.get("exit_code", 1))
                    self.pipeline_job["error_report"] = diag
                    self.pipeline_job["logs"].append(f"[异常·{diag['module']}] {diag['title']}：{diag['reason']}")
                _abort_lease()
                self.bus.publish({"source": src, "step": "recognize", "status": "error", "vlm_lock": self.get_vlm_lock_status(), "message": f"启动识别失败：{diag['title']}"})
            finally:
                _abort_lease()

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "batch_id": active["batch_id"], "source": src}


    def stop_pipeline(self) -> dict:
        """优雅中止正在运行的自动识别进程（保留已落盘进度，支持断点续跑）。"""
        with self._lock:
            proc = self._pipeline_proc
            if not self.pipeline_job.get("running"):
                return {"ok": True, "message": "当前没有正在运行的识别任务"}
            self.pipeline_job["status"] = "stopped"
            self.pipeline_job["logs"].append(f"[{core.now_str()}] 收到停止指令，正在中止识别进程...")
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
        self.bus.publish({"source": "gui", "step": "recognize", "status": "stopped", "message": "已停止自动识别（已处理进度已保存）"})
        return {"ok": True, "message": "已停止自动识别"}


    def start_retry_failed(self, batch_id: str | None = None, source: str = "gui", vlm_profile: str | None = None) -> dict:
        """在后台仅补跑当前批次失败或结构异常的图块（不重复扣费，JSON/结构异常自动降级单题重试）。"""
        diag_mod = core._load_diag_module(self.root)
        src = source if source in ("gui", "cli", "ai") else "gui"
        req_profile = str(vlm_profile or "").strip() or None
        try:
            frozen_vlm, vlm_summary = self._resolve_frozen_vlm(req_profile)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        with self._lock:
            if self.pipeline_job["running"]:
                return {"ok": False, "error": "当前已有识别或补跑任务正在运行，请稍候"}
            if self.train_job["running"]:
                return {"ok": False, "error": "当前正在执行模型微调训练，请等结束后再补跑"}
            if self.benchmark_job["running"]:
                return {"ok": False, "error": "当前正在执行本机测速，请等结束后再补跑"}
            active = core.set_active_batch(batch_id, self.batches_root) if batch_id else core.get_active_batch(self.batches_root)
            if not active:
                return {"ok": False, "error": "还没有导入批次"}
            rec_dir = Path(active["recognize_dir"])
            if not (rec_dir / "results.json").is_file():
                return {"ok": False, "error": "当前批次尚无识别结果，请先运行自动识别"}
            cur_summary = self._read_run_stats(rec_dir) or {}
            page_fail_n = int((cur_summary.get("stats") or {}).get("page_failures") or 0)
            if page_fail_n > 0:
                # 存在本地检测失败页：直接断点续跑流水线（跳过已成功缓存页与已转录题块，仅补跑失败页）
                return self.start_pipeline(active["batch_id"], source=src, vlm_profile=req_profile)
            lease_res = core.acquire_pipeline_lease(
                "retry",
                active["batch_id"],
                owner=f"hub:{src}",
                batches_root=self.batches_root,
            )
            if not lease_res.get("ok"):
                return {"ok": False, "error": lease_res.get("error") or "已有任务运行中"}
            lease_token = str(lease_res["lease"]["token"])
            self._pipeline_lease_token = lease_token
            infer_cfg = core.get_infer_settings(self.batches_root)
            self.pipeline_job.update({
                "running": True,
                "kind": "retry",
                "batch_id": active["batch_id"],
                "source": src,
                "vlm_profile": vlm_summary,
                "status": "running",
                "returncode": None,
                "exit_info": None,
                "error_report": None,
                "logs": [f"[{core.now_str()}] 启动失败图块补跑（锁定模型：{vlm_summary['label']} / {vlm_summary['model']}，不重复扣费）：{active['batch_id']}"],
            })

        def worker():
            import importlib.util
            self.bus.publish({"source": src, "step": "recognize", "status": "running", "message": "正在补跑失败图块（JSON/结构类自动单题重试，不重复扣费）..."})
            try:
                spec = importlib.util.spec_from_file_location("_retry_failed", str(self.root / "scripts" / "retry_failed_tiles.py"))
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)

                def cb(msg: str):
                    with self._lock:
                        self.pipeline_job["logs"].append(f"[补跑] {msg}")
                        if len(self.pipeline_job["logs"]) > 200:
                            self.pipeline_job["logs"] = self.pipeline_job["logs"][-200:]
                    self.bus.publish({"source": src, "step": "recognize", "status": "running", "message": msg})

                res = mod.retry_failed_grids(rec_dir, concurrency=infer_cfg["api_concurrency"], progress_cb=cb, actor=src, vlm_cfg=frozen_vlm)
                run_summary = self._read_run_stats(rec_dir)
                ok = bool(res.get("ok"))
                rem = int(res.get("remaining_failures") or 0)
                with self._lock:
                    self.pipeline_job["running"] = False
                    self.pipeline_job["returncode"] = 0 if ok else int(res.get("exit_code") or 1)
                    self.pipeline_job["exit_info"] = diag_mod.describe_exit_code(self.pipeline_job["returncode"])
                    self.pipeline_job["status"] = ("done" if rem == 0 else "warn") if ok else "error"
                    self.pipeline_job["result_summary"] = run_summary
                    if not ok:
                        self.pipeline_job["error_report"] = diag_mod.diagnose_exception(res.get("error") or "补跑失败", default_module="补跑失败图块")
                    self.pipeline_job["logs"].append(f"[补跑结束] {res.get('message') or res.get('error') or ''}")
                self.bus.publish({"source": src, "step": "recognize", "status": "done" if ok else "error", "message": res.get("message") or res.get("error") or "补跑结束"})
            except Exception as exc:
                diag = diag_mod.diagnose_exception(exc, default_module="补跑失败图块")
                with self._lock:
                    self.pipeline_job["running"] = False
                    self.pipeline_job["status"] = "error"
                    self.pipeline_job["returncode"] = diag.get("exit_code", 1)
                    self.pipeline_job["exit_info"] = diag_mod.describe_exit_code(diag.get("exit_code", 1))
                    self.pipeline_job["error_report"] = diag
                self.bus.publish({"source": src, "step": "recognize", "status": "error", "message": f"补跑失败：{diag['title']}"})
            finally:
                core.release_pipeline_lease(lease_token, self.batches_root)
                with self._lock:
                    if self._pipeline_lease_token == lease_token:
                        self._pipeline_lease_token = ""

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "batch_id": active["batch_id"], "source": src}


    def start_benchmark(self, samples: int = 4) -> dict:
        """启动本机 Batch/并发性能压测（零 API 费用，自动选出最优参数）。"""
        diag_mod = core._load_diag_module(self.root)
        with self._lock:
            if self.benchmark_job["running"]:
                return {"ok": False, "error": "本机性能压测正在进行中，请稍候完成"}
            if self.pipeline_job["running"] or self.train_job["running"]:
                return {"ok": False, "error": "当前有识别或训练任务正在占用显卡/CPU，请等结束后再测速"}
            self.benchmark_job = {
                "running": True,
                "logs": [f"[{core.now_str()}] 开始本机性能压测（抽测 {samples} 张样卷，纯本地推理不花 API 费用）..."],
                "status": "running",
                "result": None,
                "error": "",
            }

        def worker():
            import importlib.util
            self.bus.publish({"source": "gui", "step": "check", "status": "running", "message": "正在执行本机 Batch/并发性能压测（零 API 费用）..."})
            try:
                spec = importlib.util.spec_from_file_location("_perf_bench", str(self.root / "scripts" / "benchmark_local.py"))
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)

                def cb(msg: str):
                    with self._lock:
                        self.benchmark_job["logs"].append(f"[测速] {msg}")
                    self.bus.publish({"source": "gui", "step": "check", "status": "running", "message": msg})

                res = mod.run_benchmark(self.root, sample_count=max(2, min(8, int(samples))), progress_cb=cb)
                ok = bool(res.get("ok"))
                with self._lock:
                    self.benchmark_job["running"] = False
                    self.benchmark_job["status"] = "done" if ok else "error"
                    self.benchmark_job["result"] = res if ok else None
                    self.benchmark_job["error"] = "" if ok else str(res.get("error") or "压测失败")
                self.bus.publish({"source": "gui", "step": "check", "status": "done" if ok else "error", "message": res.get("summary") or res.get("error") or "压测完成"})
            except Exception as exc:
                diag = diag_mod.diagnose_exception(exc, default_module="本机性能压测")
                with self._lock:
                    self.benchmark_job["running"] = False
                    self.benchmark_job["status"] = "error"
                    self.benchmark_job["error"] = f"【{diag['module']}】{diag['title']}：{diag['reason']}（建议：{diag['fix']}）"
                self.bus.publish({"source": "gui", "step": "check", "status": "error", "message": f"性能压测失败：{diag['title']}"})

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True}
