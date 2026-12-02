# -*- coding: utf-8 -*-
"""工作台 POST 配置、协作心跳、VLM/定价与环境修复路由模块。"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from apps.workbench import agent_providers, core
from apps.workbench.state_services import _load_pricing_mod


def handle_post_public(self, state, path: str, body: dict) -> bool:
    # 协作者 & 主机均可调用的接口
    if path == "/api/presence":
        cid = str(body.get("client_id") or self.client_address[0])[:64]
        name = str(body.get("name") or "成员").strip()[:24] or "成员"
        task = str(body.get("task") or "总览").strip()[:24]
        state.presence[cid] = {
            "name": name,
            "role": "host" if self._is_host() else "collaborator",
            "task": task,
            "seen": time.time(),
        }
        self._send_json(200, {"ok": True})
        return True

    if path == "/api/service/ensure":
        try:
            res = state.start_service(str(body.get("task_id") or ""), extra=body)
            self._send_json(200, res)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/open-edit":
        # 从人工复审（整页核对）单张试卷一键进入三合一标框修改子界面
        try:
            raw_name = str(body.get("page_name") or "").strip()
            safe_name = Path(raw_name).name if raw_name else ""
            stem = Path(safe_name).stem if safe_name else ""
            if not stem or stem in (".", "..") or "/" in stem or "\\" in stem:
                raise ValueError("非法的试卷文件名")
            m1_imgs = (state.root / "data" / "m1" / "images").resolve()
            m1_imgs.mkdir(parents=True, exist_ok=True)
            target = (m1_imgs / f"{stem}.jpg").resolve()
            if target.parent != m1_imgs:
                raise ValueError("非法的目标文件路径")
            if not target.is_file():
                # 按需从当前活跃批次复制一份（非破坏性），确保单张一定可编辑
                active = core.get_active_batch(state.batches_root)
                if active:
                    src_dir = Path(active["images_dir"]).resolve()
                    for cand_name in (safe_name, f"{stem}.jpg"):
                        cand = (src_dir / cand_name).resolve()
                        if cand.is_relative_to(src_dir) and cand.is_file():
                            import shutil
                            shutil.copy2(cand, target)
                            break
            res = state.start_service("annotate", extra={"m": "m1"})
            self._send_json(200, {"ok": True, "port": res["port"], "stem": stem, "synced": target.is_file()})
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    return False


def handle_post_config(self, state, path: str, body: dict) -> bool:
    if path == "/api/event":
        state.bus.publish(body)
        self._send_json(200, {"ok": True})
        return True

    if path == "/api/config":
        patch = {}
        if "opencode_path" in body:
            patch["opencode_path"] = str(body["opencode_path"] or "").strip()
        if "zcode_exe" in body:
            patch["zcode_exe"] = str(body["zcode_exe"] or "").strip()
        if "zcode_cli" in body:
            patch["zcode_cli"] = str(body["zcode_cli"] or "").strip()
        if "agent_paths" in body and isinstance(body["agent_paths"], dict):
            existing_ap = dict(core.load_config(state.batches_root).get("agent_paths") or {})
            for k, v in body["agent_paths"].items():
                if k in agent_providers.PROVIDER_META:
                    existing_ap[k] = str(v or "").strip()
            patch["agent_paths"] = existing_ap
        if "agent_custom_cmd" in body:
            patch["agent_custom_cmd"] = str(body["agent_custom_cmd"] or "").strip()
        if "ai_helper_provider" in body:
            prov = str(body["ai_helper_provider"] or "auto").strip().lower()
            allowed_prov = ("auto",) + agent_providers.PROVIDER_ORDER
            patch["ai_helper_provider"] = prov if prov in allowed_prov else "auto"
        if "ai_default_mode" in body:
            dm = str(body["ai_default_mode"] or "yolo").strip().lower()
            patch["ai_default_mode"] = dm if dm in ("yolo", "guarded", "plan") else "yolo"
        if "ai_default_screenshot" in body:
            patch["ai_default_screenshot"] = bool(body["ai_default_screenshot"])
        if "infer_device" in body:
            dev = str(body["infer_device"] or "auto").strip()
            patch["infer_device"] = dev if dev in ("auto", "cpu", "cuda:0", "cuda") else "auto"
        if "yolo_batch" in body:
            patch["yolo_batch"] = max(0, min(16, int(body["yolo_batch"] or 0)))
        if "cpu_workers" in body:
            patch["cpu_workers"] = max(0, min(16, int(body["cpu_workers"] or 0)))
        if "api_concurrency" in body:
            patch["api_concurrency"] = max(1, min(12, int(body["api_concurrency"] or 4)))
        if "work_mode" in body:
            wm = str(body["work_mode"] or "grading").strip().lower()
            patch["work_mode"] = wm if wm in ("grading", "iteration") else "grading"
        if "mode_transition" in body:
            mt = str(body["mode_transition"] or "wave_flip").strip().lower()
            patch["mode_transition"] = mt if mt in ("wave_flip", "fade_flip") else "wave_flip"
        if "memory_crops" in body:
            patch["memory_crops"] = bool(body["memory_crops"])
        if "filter_unmatched_m3" in body:
            patch["filter_unmatched_m3"] = bool(body["filter_unmatched_m3"])
        if "training_db_dir" in body:
            patch["training_db_dir"] = str(body["training_db_dir"] or "").strip()
        if "training_db_enabled" in body:
            patch["training_db_enabled"] = bool(body["training_db_enabled"])
        if "last_benchmark" in body and isinstance(body["last_benchmark"], dict):
            patch["last_benchmark"] = body["last_benchmark"]
        if "dismiss_env_warnings" in body and isinstance(body["dismiss_env_warnings"], list):
            cur_dis = dict(core.load_config(state.batches_root).get("dismissed_env_warnings") or {})
            for entry in body["dismiss_env_warnings"]:
                if isinstance(entry, dict):
                    wid = str(entry.get("id") or "").strip()
                    det = str(entry.get("detail") or "").strip()
                    if wid and det:
                        cur_dis[wid] = det
            patch["dismissed_env_warnings"] = cur_dis
        if "restore_env_warnings" in body:
            rv = body["restore_env_warnings"]
            if rv is True or rv == "all":
                patch["dismissed_env_warnings"] = {}
            elif isinstance(rv, list):
                cur_dis = dict(core.load_config(state.batches_root).get("dismissed_env_warnings") or {})
                for wid in rv:
                    cur_dis.pop(str(wid), None)
                patch["dismissed_env_warnings"] = cur_dis
        cfg = core.save_config(patch, state.batches_root)
        # 若切换了工作模式且 8904 正在运行，后台线程异步热同步给 8904，绝不阻塞切模式响应
        if "work_mode" in patch:
            _wm_val = patch["work_mode"]
            def _sync_8904_mode(_mode: str = _wm_val) -> None:
                try:
                    req_wm = urllib.request.Request(
                        "http://127.0.0.1:8904/api/work-mode",
                        data=json.dumps({"work_mode": _mode}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-AutoGrade-Internal": "cli"},
                        method="POST",
                    )
                    urllib.request.urlopen(req_wm, timeout=1.0).close()
                except Exception:
                    pass
            threading.Thread(target=_sync_8904_mode, daemon=True).start()
        agent_keys = {"opencode_path", "zcode_exe", "zcode_cli", "agent_paths", "agent_custom_cmd", "ai_helper_provider"}
        check_keys = agent_keys | {"dismissed_env_warnings", "infer_device", "training_db_dir", "training_db_enabled"}
        need_agents = bool(agent_keys & set(patch.keys())) or state._agents_cache is None
        need_check = bool(check_keys & set(patch.keys())) or state.last_check is None
        if need_check:
            state.last_check = core.check_environment(state.root, state.batches_root, deep=False)
        if need_agents:
            agents_res = agent_providers.detect_all_agents(cfg, deep=False)
            state._agents_cache = (time.time(), agents_res)
        else:
            agents_res = state._agents_cache[1]
        cur_mode = core.get_work_mode(state.batches_root)
        state.bus.publish({
            "source": str(body.get("source") or "gui"),
            "step": "work_mode" if "work_mode" in patch else "check",
            "status": "done",
            "work_mode": cur_mode,
            "message": f"已切换到{'改试卷模式' if cur_mode == 'grading' else '模型迭代模式'}" if "work_mode" in patch else "工作台配置已更新",
        })
        self._send_json(200, {
            "ok": True,
            "config": cfg,
            "work_mode": cur_mode,
            "mode_transition": str(cfg.get("mode_transition") or "wave_flip"),
            "training_db": core.get_training_db_status(state.root, state.batches_root),
            "agents": agents_res,
            "infer_settings": core.get_infer_settings(state.batches_root),
            "check": state.last_check,
        })
        return True

    if path == "/api/training-db":
        patch = {}
        if "training_db_dir" in body:
            patch["training_db_dir"] = str(body["training_db_dir"] or "").strip()
        if "training_db_enabled" in body:
            patch["training_db_enabled"] = bool(body["training_db_enabled"])
        if patch:
            core.save_config(patch, state.batches_root)
        st = core.get_training_db_status(state.root, state.batches_root)
        if body.get("ensure_dirs"):
            base = Path(st["training_db_dir"])
            for sub_d in ("m1/images", "m1/labels", "m2/images", "m2/labels", "m3/images", "m3/labels", "m4/images", "m4/labels", "m4/log", "choice"):
                (base / sub_d).mkdir(parents=True, exist_ok=True)
            st = core.get_training_db_status(state.root, state.batches_root)
        self._send_json(200, {"ok": True, **st})
        return True

    if path == "/api/training-db/open":
        st = core.get_training_db_status(state.root, state.batches_root)
        target = Path(st["training_db_dir"])
        target.mkdir(parents=True, exist_ok=True)
        try:
            if os.name == "nt":
                os.startfile(str(target))
            else:
                subprocess.Popen(["xdg-open", str(target)])
            self._send_json(200, {"ok": True, "path": str(target)})
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/memory/preflight":
        try:
            from engine.memory_budget import run_memory_crop_preflight
            bid = str(body.get("batch_id") or "").strip()
            batch = (
                next((b for b in core.list_batches(state.batches_root) if b["batch_id"] == bid), None)
                if bid else core.get_active_batch(state.batches_root)
            )
            if not batch:
                self._send_json(400, {"ok": False, "error": "当前还没有导入试卷批次"})
                return True
            imgs = core.list_batch_image_paths(batch)
            infer_cfg = core.get_infer_settings(state.batches_root)
            plan = run_memory_crop_preflight(
                imgs,
                grid_size=1500,
                requested_concurrency=int(body.get("concurrency") or infer_cfg.get("api_concurrency") or 4),
                requested_yolo_batch=int(body.get("yolo_batch") or infer_cfg.get("yolo_batch") or 0),
            )
            plan["batch_id"] = batch["batch_id"]
            state.last_memory_plan = plan
            self._send_json(200, plan)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"内存预检失败：{exc}"})
        return True

    if path == "/api/config/import":
        # 一键导入整包配置（工作台参数 + Agent 路径 + VLM 多档案/密钥 + 可选自定义单价），自动脱敏返回
        vlm_part = body.get("vlm") if isinstance(body.get("vlm"), dict) else {}
        env_part = body.get("env") if isinstance(body.get("env"), dict) else {}
        touches_vlm = bool(vlm_part) or any(
            k in env_part for k in ("VLM_PROVIDER", "VLM_BASE_URL", "VLM_MODEL", "VLM_API_KEY", "ARK_API_KEY")
        )
        if touches_vlm:
            vlm_lock = state.get_vlm_lock_status()
            if vlm_lock.get("locked"):
                self._send_json(409, {
                    "ok": False,
                    "locked": True,
                    "vlm_lock": vlm_lock,
                    "error": f"当前有任务运行中（{vlm_lock.get('reason')}），运行过程中禁止修改或切换大模型配置，请等任务结束后再导入",
                })
                return True
        app_cfg = core._load_app_config_module(state.root)
        imp_res = app_cfg.import_config_bundle(body, root=state.root, batches_root=state.batches_root)
        if not imp_res.get("ok"):
            self._send_json(400, imp_res)
            return True
        applied = list(imp_res.get("applied") or [])
        pricing_part = body.get("pricing_overrides") if isinstance(body.get("pricing_overrides"), list) else []
        if pricing_part:
            pricing_mod = _load_pricing_mod(state.root)
            for pr in pricing_part:
                if isinstance(pr, dict) and pr.get("model"):
                    pricing_mod.save_custom_price_override(
                        model_id=str(pr["model"]),
                        input_per_m=float(pr["input_per_m"]),
                        output_per_m=float(pr["output_per_m"]),
                        cache_hit_per_m=(float(pr["cache_hit_per_m"]) if pr.get("cache_hit_per_m") not in (None, "") else None),
                        root=state.root,
                    )
            applied.append(f"自定义模型单价({len(pricing_part)}项)")
        state.last_check = core.check_environment(state.root, state.batches_root, deep=False)
        msg = "配置导入完成：" + ("、".join(applied) if applied else "无变更")
        vlm_safe = core.get_vlm_settings(state.root)
        state.bus.publish({
            "source": str(body.get("source") or "ai"),
            "step": "vlm" if touches_vlm else "check",
            "status": "done",
            "vlm": vlm_safe,
            "vlm_lock": state.get_vlm_lock_status(),
            "message": msg,
        })
        self._send_json(200, {
            "ok": True,
            "applied": applied,
            "message": msg,
            "vlm": vlm_safe,
            "vlm_lock": state.get_vlm_lock_status(),
            "config": core.load_config(state.batches_root),
        })
        return True

    if path == "/api/check/sync":
        rep = body.get("report")
        if isinstance(rep, dict) and "items" in rep:
            state.last_check = rep
        else:
            deep = bool(body.get("deep"))
            state.last_check = core.check_environment(state.root, state.batches_root, deep=deep)
        src = str(body.get("source") or "cli")
        ok_c = bool((state.last_check or {}).get("ok"))
        err_n = int((state.last_check or {}).get("error_count") or 0)
        state.bus.publish({
            "source": src,
            "step": "check",
            "status": "done" if ok_c else "error",
            "message": "环境自检全部通过（已同步）" if ok_c else f"环境自检发现 {err_n} 项异常（已同步）",
        })
        self._send_json(200, {"ok": True, "last_check": state.last_check})
        return True

    if path == "/api/repair/pip":
        rep = core.check_environment(state.root, state.batches_root)
        pkgs = body.get("packages") or rep["missing_packages"]
        state.bus.publish({"source": "gui", "step": "repair_pip", "status": "running", "message": f"正在测速选源并安装：{', '.join(pkgs) or '无'}"})
        res = core.install_packages(pkgs, progress_cb=lambda m: state.bus.publish({"source": "gui", "step": "repair_pip", "status": "running", "message": m}))
        state.bus.publish({"source": "gui", "step": "repair_pip", "status": "done" if res["ok"] else "error", "message": "依赖安装完成" if res["ok"] else "安装失败，建议点「求助 AI」"})
        self._send_json(200, res)
        return True

    if path == "/api/repair/weights":
        pwd = str(body.get("password") or "")
        delete_archive = bool(body.get("delete_archive"))
        state.bus.publish({"source": "gui", "step": "repair_weights", "status": "running", "message": "正在校验并解压模型权重..."})
        res = core.unpack_weights(pwd, root=state.root, delete_archive=delete_archive)
        if res.get("ok"):
            state.last_check = core.check_environment(state.root, state.batches_root, deep=False)
        state.bus.publish({"source": "gui", "step": "repair_weights", "status": "done" if res["ok"] else "error", "message": res.get("message") or res.get("error") or ""})
        self._send_json(200 if res["ok"] else 400, res)
        return True

    if path == "/api/repair/weights/delete-archive":
        res = core.delete_weight_archive(root=state.root, require_weights_ready=True)
        if res.get("ok"):
            state.last_check = core.check_environment(state.root, state.batches_root, deep=False)
        state.bus.publish({
            "source": str(body.get("source") or "gui"),
            "step": "repair_weights",
            "status": "done" if res.get("ok") else "error",
            "message": res.get("message") or res.get("error") or "",
        })
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    if path == "/api/vlm/select":
        vlm_lock = state.get_vlm_lock_status()
        if vlm_lock.get("locked"):
            self._send_json(409, {
                "ok": False,
                "locked": True,
                "vlm_lock": vlm_lock,
                "error": f"当前有任务运行中（{vlm_lock.get('reason')}），严禁在运行过程中切换大模型，请等待任务结束或先停止任务后再切换",
            })
            return True
        pid = str(body.get("profile_id") or body.get("id") or "").strip()
        res = core.select_vlm_profile(pid, root=state.root)
        if res.get("ok"):
            state.last_check = core.check_environment(state.root, state.batches_root, deep=False)
            state.bus.publish({
                "source": str(body.get("source") or "gui"),
                "step": "vlm",
                "status": "done",
                "vlm": res.get("config"),
                "vlm_lock": state.get_vlm_lock_status(),
                "message": res.get("message") or "",
            })
        self._send_json(200 if res.get("ok") else 400, {**res, "vlm_lock": state.get_vlm_lock_status()})
        return True

    if path == "/api/vlm/profile/delete":
        pid = str(body.get("profile_id") or body.get("id") or "").strip()
        vlm_lock = state.get_vlm_lock_status()
        cur_vlm = core.get_vlm_settings(state.root)
        if vlm_lock.get("locked") and pid and pid == cur_vlm.get("active"):
            self._send_json(409, {
                "ok": False,
                "locked": True,
                "vlm_lock": vlm_lock,
                "error": f"当前正在使用该模型执行任务（{vlm_lock.get('reason')}），无法删除运行中的模型档案",
            })
            return True
        res = core.delete_vlm_profile(pid, root=state.root)
        if res.get("ok"):
            state.last_check = core.check_environment(state.root, state.batches_root, deep=False)
            state.bus.publish({
                "source": str(body.get("source") or "gui"),
                "step": "vlm",
                "status": "done",
                "vlm": res.get("config"),
                "vlm_lock": state.get_vlm_lock_status(),
                "message": res.get("message") or "",
            })
        self._send_json(200 if res.get("ok") else 400, {**res, "vlm_lock": state.get_vlm_lock_status()})
        return True

    if path == "/api/vlm/config":
        vlm_lock = state.get_vlm_lock_status()
        cur_vlm = core.get_vlm_settings(state.root)
        req_pid = str(body.get("profile_id") or body.get("id") or "").strip()
        req_activate = bool(body.get("activate", True))
        if vlm_lock.get("locked"):
            # 运行中允许仅保存一个非当前运行中的备用档案（activate=False 且非 active）；其余切换或修改运行中档案一律 409 拦截
            if req_activate or not req_pid or req_pid == cur_vlm.get("active"):
                self._send_json(409, {
                    "ok": False,
                    "locked": True,
                    "vlm_lock": vlm_lock,
                    "error": f"当前有任务运行中（{vlm_lock.get('reason')}），运行过程中禁止切换或改动当前运行模型，请等任务结束后再操作",
                })
                return True
        res = core.save_vlm_settings(
            provider=str(body.get("provider") or "doubao"),
            base_url=str(body.get("base_url") or ""),
            api_key=str(body.get("api_key") or ""),
            model=str(body.get("model") or ""),
            root=state.root,
            profile_id=req_pid,
            label=str(body.get("label") or ""),
            clear_api_key=bool(body.get("clear_api_key", False)),
            activate=req_activate,
        )
        if res.get("ok"):
            state.last_check = core.check_environment(state.root, state.batches_root, deep=False)
        state.bus.publish({
            "source": str(body.get("source") or "gui"),
            "step": "vlm",
            "status": "done" if res.get("ok") else "error",
            "vlm": res.get("config"),
            "vlm_lock": state.get_vlm_lock_status(),
            "message": res.get("message") or res.get("error") or "",
        })
        self._send_json(200 if res.get("ok") else 400, {**res, "vlm_lock": state.get_vlm_lock_status()})
        return True

    if path == "/api/vlm/test":
        res = core.test_vlm_settings(
            provider=str(body.get("provider") or ""),
            base_url=str(body.get("base_url") or ""),
            api_key=str(body.get("api_key") or ""),
            model=str(body.get("model") or ""),
            root=state.root,
            profile_id=str(body.get("profile_id") or body.get("id") or ""),
        )
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    if path == "/api/pricing/refresh":
        try:
            pricing_mod = _load_pricing_mod(state.root)
            cache = pricing_mod.crawl_and_save_pricing(root=state.root)
            vlm_cfg = core.get_vlm_settings(state.root)
            q_model = str(body.get("model") or vlm_cfg.get("model") or "").strip()
            q_prov = str(body.get("provider") or vlm_cfg.get("provider") or "").strip()
            matched = pricing_mod.lookup_model_price(q_model, provider=q_prov, root=state.root)
            ok_provs = sum(1 for p in (cache.get("providers") or {}).values() if p.get("ok"))
            self._send_json(200, {
                "ok": True,
                "price": matched,
                "crawled_at": str(cache.get("crawled_at") or ""),
                "model_count": len(cache.get("models") or {}),
                "ok_providers": ok_provs,
                "providers": cache.get("providers") or {},
                "message": f"已抓取 {ok_provs} 家官网，永久保存 {len(cache.get('models') or {})} 个模型定价",
            })
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/pricing/override":
        try:
            pricing_mod = _load_pricing_mod(state.root)
            model_id = str(body.get("model") or "").strip()
            in_rate = float(body.get("input_per_m"))
            out_rate = float(body.get("output_per_m"))
            raw_cache = body.get("cache_hit_per_m")
            cache_rate = float(raw_cache) if raw_cache not in (None, "") else None
            saved = pricing_mod.save_custom_price_override(
                model_id=model_id,
                input_per_m=in_rate,
                output_per_m=out_rate,
                cache_hit_per_m=cache_rate,
                root=state.root,
            )
            self._send_json(200, {"ok": True, "price": saved, "message": f"已永久保存 {model_id} 自定义单价"})
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        return True

    if path == "/api/repair/env":
        key = str(body.get("key") or "VLM_API_KEY")
        val = str(body.get("value") or "")
        if key in ("VLM_PROVIDER", "VLM_BASE_URL", "VLM_MODEL", "VLM_API_KEY", "ARK_API_KEY"):
            vlm_lock = state.get_vlm_lock_status()
            if vlm_lock.get("locked"):
                self._send_json(409, {
                    "ok": False,
                    "locked": True,
                    "vlm_lock": vlm_lock,
                    "error": f"当前有任务运行中（{vlm_lock.get('reason')}），运行过程中禁止修改大模型密钥配置",
                })
                return True
        res = core.save_env_key(key, val, root=state.root)
        state.bus.publish({"source": "gui", "step": "vlm", "status": "done" if res["ok"] else "error", "vlm": core.get_vlm_settings(state.root), "message": res.get("message") or res.get("error") or ""})
        self._send_json(200 if res["ok"] else 400, res)
        return True

    if path == "/api/repair/agent":
        res = state.start_ai_helper(body)
        self._send_json(200 if res.get("ok") else 400, res)
        return True

    return False
