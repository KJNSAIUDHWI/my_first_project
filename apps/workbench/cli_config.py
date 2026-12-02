# -*- coding: utf-8 -*-
"""统一工作台 CLI 配置、权重、Agent、离屏截图与 UI 协同命令。"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.workbench import agent_providers, capture as capture_mod, core  # noqa: E402
from apps.workbench.cli_common import (  # noqa: E402
    _emit_output,
    _hub_alive,
    _hub_request,
    _hub_url,
    _review_request,
)

def cmd_config(args, t0: float) -> int:
    hub = _hub_url(args)
    action = getattr(args, "action", "get") or "get"

    if action == "get":
        cfg = core.load_config()
        vlm = core.get_vlm_settings(ROOT)
        infer = core.get_infer_settings()
        agents = agent_providers.detect_all_agents(cfg, deep=False)
        data = {"workbench": cfg, "vlm": vlm, "infer_settings": infer, "agents": agents}
        lines = [
            f"大模型 API：{vlm.get('provider')} / {vlm.get('model')}（密钥：{vlm.get('api_key_masked') or '未配置'}）",
            f"推理参数：device={infer.get('infer_device')} batch={infer.get('yolo_batch')} workers={infer.get('cpu_workers')} api_conc={infer.get('api_concurrency')}",
            f"默认 AI Agent：{agents.get('recommended')}（可用：{', '.join(agents.get('available') or []) or '无'}）",
        ]
        return _emit_output(args, command="config.get", ok=True, exit_code=0, data=data, t0=t0, text_lines=lines)

    if action == "set":
        patch: dict[str, Any] = {"source": "cli"}
        if getattr(args, "infer_device", None) is not None:
            patch["infer_device"] = args.infer_device
        if getattr(args, "yolo_batch", None) is not None:
            patch["yolo_batch"] = int(args.yolo_batch)
        if getattr(args, "cpu_workers", None) is not None:
            patch["cpu_workers"] = int(args.cpu_workers)
        if getattr(args, "api_concurrency", None) is not None:
            patch["api_concurrency"] = int(args.api_concurrency)
        if getattr(args, "agent_provider", None) is not None:
            patch["ai_helper_provider"] = args.agent_provider
        if getattr(args, "ai_mode", None) is not None:
            patch["ai_default_mode"] = args.ai_mode
        if getattr(args, "ai_screenshot", None) is not None:
            patch["ai_default_screenshot"] = str(args.ai_screenshot).lower() in ("1", "true", "yes", "on")
        if getattr(args, "custom_agent_cmd", None) is not None:
            patch["agent_custom_cmd"] = args.custom_agent_cmd
        if getattr(args, "work_mode", None) is not None:
            patch["work_mode"] = args.work_mode
        if getattr(args, "memory_crops", None) is not None:
            patch["memory_crops"] = str(args.memory_crops).lower() in ("1", "true", "yes", "on")
        if getattr(args, "training_db_dir", None) is not None:
            patch["training_db_dir"] = args.training_db_dir
        ap_list = getattr(args, "agent_path", None) or []
        if ap_list:
            ap_map: dict[str, str] = {}
            for item in ap_list:
                if "=" in item:
                    k, v = item.split("=", 1)
                    ap_map[k.strip().lower()] = v.strip()
            if ap_map:
                patch["agent_paths"] = ap_map

        if _hub_alive(hub):
            ok_h, _, res = _hub_request(hub, "POST", "/api/config", patch, timeout=min(10.0, args.timeout))
            if ok_h and res.get("ok"):
                return _emit_output(args, command="config.set", ok=True, exit_code=0, data={**res, "via_hub": True}, t0=t0, text_lines=["工作台配置已更新并同步至界面"])
        patch.pop("source", None)
        if "agent_paths" in patch:
            cur_ap = dict(core.load_config().get("agent_paths") or {})
            cur_ap.update(patch["agent_paths"])
            patch["agent_paths"] = cur_ap
        cfg = core.save_config(patch)
        return _emit_output(args, command="config.set", ok=True, exit_code=0, data={"config": cfg, "via_hub": False}, t0=t0, text_lines=["工作台配置已保存"])

    if action == "profiles":
        vlm = core.get_vlm_settings(ROOT)
        vlm_lock = None
        if _hub_alive(hub):
            ok_h, _, res = _hub_request(hub, "GET", "/api/vlm/config", timeout=min(8.0, args.timeout))
            if ok_h and isinstance(res, dict) and res.get("ok"):
                if isinstance(res.get("profiles"), list):
                    vlm = res
                vlm_lock = res.get("vlm_lock")
        profs = vlm.get("profiles") or []
        lines = [f"大模型配置档案（共 {len(profs)} 个，当前生效：{vlm.get('active')} · 配置文件：{vlm.get('config_file') or 'config.json'}）："]
        for p in profs:
            mark = "*" if p.get("is_active") else " "
            ktxt = p.get("api_key_masked") or "未填 Key"
            lines.append(f"  {mark} [{p['id']}] {p['label']} | {p['provider']} / {p['model']} | {ktxt}")
        if vlm_lock and vlm_lock.get("locked"):
            lines.append(f"  [锁定] {vlm_lock.get('reason')}（运行中禁止热切换）")
        return _emit_output(args, command="config.profiles", ok=True, exit_code=0, data={"vlm": vlm, "vlm_lock": vlm_lock}, t0=t0, text_lines=lines)

    if action == "select-vlm":
        pid = str(getattr(args, "profile", "") or "").strip()
        if not pid:
            return _emit_output(args, command="config.select-vlm", ok=False, exit_code=2, data={}, error="请通过 --profile 指定要切换的模型档案 ID", t0=t0)
        via_hub = False
        if _hub_alive(hub):
            ok_h, code_h, res = _hub_request(hub, "POST", "/api/vlm/select", {"profile_id": pid, "source": "cli"}, timeout=min(10.0, args.timeout))
            via_hub = True
            if not ok_h or not res.get("ok"):
                return _emit_output(args, command="config.select-vlm", ok=False, exit_code=1, data={**res, "http_status": code_h, "via_hub": True}, error=str(res.get("error") or f"切换失败 (HTTP {code_h})"), t0=t0)
        else:
            lease = core.read_pipeline_lease()
            if isinstance(lease, dict) and lease.get("active"):
                return _emit_output(args, command="config.select-vlm", ok=False, exit_code=1, data={"locked": True, "lease": lease}, error=f"当前有任务运行中（{lease.get('kind')} / {lease.get('batch_id')}），严禁运行中切换大模型", t0=t0)
            res = core.select_vlm_profile(pid, root=ROOT)
            if not res.get("ok"):
                return _emit_output(args, command="config.select-vlm", ok=False, exit_code=1, data=res, error=str(res.get("error") or "切换失败"), t0=t0)
        return _emit_output(args, command="config.select-vlm", ok=True, exit_code=0, data={**res, "via_hub": via_hub}, t0=t0, text_lines=[str(res.get("message") or f"已切换为 {pid}")])

    if action == "delete-vlm":
        pid = str(getattr(args, "profile", "") or "").strip()
        if not pid:
            return _emit_output(args, command="config.delete-vlm", ok=False, exit_code=2, data={}, error="请通过 --profile 指定要删除的模型档案 ID", t0=t0)
        via_hub = False
        if _hub_alive(hub):
            ok_h, code_h, res = _hub_request(hub, "POST", "/api/vlm/profile/delete", {"profile_id": pid, "source": "cli"}, timeout=min(10.0, args.timeout))
            via_hub = True
            if not ok_h or not res.get("ok"):
                return _emit_output(args, command="config.delete-vlm", ok=False, exit_code=1, data={**res, "http_status": code_h, "via_hub": True}, error=str(res.get("error") or f"删除失败 (HTTP {code_h})"), t0=t0)
        else:
            res = core.delete_vlm_profile(pid, root=ROOT)
            if not res.get("ok"):
                return _emit_output(args, command="config.delete-vlm", ok=False, exit_code=1, data=res, error=str(res.get("error") or "删除失败"), t0=t0)
        return _emit_output(args, command="config.delete-vlm", ok=True, exit_code=0, data={**res, "via_hub": via_hub}, t0=t0, text_lines=[str(res.get("message") or f"已删除 {pid}")])

    if action == "set-vlm":
        api_key = str(getattr(args, "api_key", "") or "").strip()
        key_env = str(getattr(args, "api_key_env", "") or "").strip()
        if not api_key and key_env:
            api_key = str(os.environ.get(key_env) or "").strip()
        req_pid = str(getattr(args, "profile", "") or "").strip()
        req_activate = not bool(getattr(args, "no_activate", False))
        payload = {
            "profile_id": req_pid,
            "label": str(getattr(args, "label", "") or "").strip(),
            "provider": str(getattr(args, "provider", "") or core.get_vlm_settings(ROOT).get("provider") or "doubao"),
            "base_url": str(getattr(args, "base_url", "") or ""),
            "model": str(getattr(args, "model", "") or ""),
            "api_key": api_key,
            "activate": req_activate,
            "source": "cli",
        }
        via_hub = False
        if _hub_alive(hub):
            ok_h, code_h, res = _hub_request(hub, "POST", "/api/vlm/config", payload, timeout=min(12.0, args.timeout))
            via_hub = True
            if not ok_h:
                res = {**res, "ok": False, "http_status": code_h}
        else:
            res = core.save_vlm_settings(
                provider=payload["provider"],
                base_url=payload["base_url"],
                api_key=payload["api_key"],
                model=payload["model"],
                root=ROOT,
                profile_id=req_pid,
                label=payload["label"],
                activate=req_activate,
            )
        if not res.get("ok"):
            return _emit_output(args, command="config.set-vlm", ok=False, exit_code=1, data=res, error=str(res.get("error") or "保存 VLM 配置失败"), t0=t0)
        test_res = None
        if getattr(args, "test", False):
            test_res = core.test_vlm_settings(root=ROOT, profile_id=str(res.get("profile_id") or req_pid))
        cfg_safe = res.get("config") or core.get_vlm_settings(ROOT)
        lines = [str(res.get("message") or f"已写入大模型配置：{cfg_safe.get('provider')} / {cfg_safe.get('model')}")]
        if test_res is not None:
            lines.append("连通测试：" + ("通过" if test_res.get("ok") else f"失败：{test_res.get('error')}"))
        ok_all = bool(res.get("ok") and (test_res is None or test_res.get("ok")))
        return _emit_output(args, command="config.set-vlm", ok=ok_all, exit_code=0 if ok_all else 1, data={"config": cfg_safe, "profile_id": res.get("profile_id"), "test": test_res, "via_hub": via_hub}, error="" if ok_all else str((test_res or {}).get("error") or ""), t0=t0, text_lines=lines)

    if action == "export":
        inc_sec = bool(getattr(args, "include_secrets", False))
        app_cfg = core._load_app_config_module(ROOT)
        bundle = {
            "exported_at": core.now_str(),
            **app_cfg.export_config_bundle(ROOT, include_secrets=inc_sec),
        }
        out_p = getattr(args, "out", "") or ""
        if out_p:
            p = Path(out_p).resolve()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
            safe_data = {"path": str(p), "include_secrets": inc_sec, "vlm_active": bundle["vlm"].get("active", ""), "profiles_count": len(bundle["vlm"].get("profiles") or {})}
            return _emit_output(args, command="config.export", ok=True, exit_code=0, data=safe_data, t0=t0, text_lines=[f"已导出配置包到：{p}（{'含密钥，请妥善保管勿上传 Git' if inc_sec else '已脱敏不含密钥'}）"])
        # 直接输出到 stdout 时绝不返回明文密钥
        bundle_safe = {
            "exported_at": core.now_str(),
            **app_cfg.export_config_bundle(ROOT, include_secrets=False),
        }
        return _emit_output(args, command="config.export", ok=True, exit_code=0, data=bundle_safe, t0=t0, text_lines=[json.dumps(bundle_safe, ensure_ascii=False, indent=2)])

    if action == "import":
        fpath = str(getattr(args, "file", "") or "").strip()
        if not fpath or not Path(fpath).is_file():
            return _emit_output(args, command="config.import", ok=False, exit_code=2, data={}, error=f"找不到配置文件：{fpath}", t0=t0)
        raw_txt = Path(fpath).read_text(encoding="utf-8-sig")
        if Path(fpath).suffix.lower() == ".env" or (not raw_txt.lstrip().startswith("{") and "=" in raw_txt):
            env_dict: dict[str, str] = {}
            for ln in raw_txt.splitlines():
                s = ln.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                env_dict[k.strip()] = v.strip().strip('"').strip("'")
            payload = {"env": env_dict, "source": "cli"}
        else:
            payload = json.loads(raw_txt)
            if not isinstance(payload, dict):
                return _emit_output(args, command="config.import", ok=False, exit_code=2, data={}, error="配置文件必须是 JSON 对象或 .env 文件", t0=t0)
            payload["source"] = "cli"

        via_hub = False
        if _hub_alive(hub):
            ok_h, code_h, res = _hub_request(hub, "POST", "/api/config/import", payload, timeout=min(15.0, args.timeout))
            via_hub = True
            if not ok_h:
                res = {**res, "ok": False, "http_status": code_h}
        else:
            app_cfg = core._load_app_config_module(ROOT)
            res = app_cfg.import_config_bundle(payload, root=ROOT)

        test_res = core.test_vlm_settings(root=ROOT) if (res.get("ok") and getattr(args, "test", False)) else None
        ok_all = bool(res.get("ok") and (test_res is None or test_res.get("ok")))
        lines = [str(res.get("message") or "配置已导入")]
        if test_res is not None:
            lines.append("连通测试：" + ("通过" if test_res.get("ok") else f"失败：{test_res.get('error')}"))
        return _emit_output(args, command="config.import", ok=ok_all, exit_code=0 if ok_all else 1, data={**res, "test": test_res, "via_hub": via_hub}, error="" if ok_all else str((test_res or res).get("error") or ""), t0=t0, text_lines=lines)

    return _emit_output(args, command="config", ok=False, exit_code=2, data={}, error=f"不支持的 config 操作：{action}", t0=t0)


def cmd_weights(args, t0: float) -> int:
    hub = _hub_url(args)
    action = str(getattr(args, "action", "unpack") or "unpack").strip().lower()
    if action == "status":
        info = core.describe_weight_archive(ROOT)
        rep = core.check_environment(ROOT, core.DEFAULT_BATCHES_ROOT, deep=False)
        missing = list(rep.get("missing_weights") or [])
        lines = []
        if info.get("found"):
            enc_txt = "加密" if info.get("encrypted") else "未加密"
            lines.append(f"已检测到权重包：{info.get('rel_path')}（{info.get('size_mb')} MB · {str(info.get('format') or '').upper()} · {enc_txt}）")
        else:
            lines.append("根目录未检测到权重压缩包（.7z / .zip）")
        lines.append("本地模型权重：" + ("全部就绪" if not missing else f"缺少 {', '.join(missing)}"))
        return _emit_output(
            args,
            command="weights.status",
            ok=True,
            exit_code=0,
            data={"archive": info, "missing_weights": missing, "weights_ready": len(missing) == 0},
            t0=t0,
            text_lines=lines,
        )

    if action == "clean":
        if _hub_alive(hub):
            ok_h, _, res = _hub_request(hub, "POST", "/api/repair/weights/delete-archive", {"source": "cli"}, timeout=max(30.0, args.timeout))
            if ok_h:
                ok = bool(res.get("ok"))
                return _emit_output(
                    args,
                    command="weights.clean",
                    ok=ok,
                    exit_code=0 if ok else 1,
                    data={**res, "via_hub": True},
                    error="" if ok else str(res.get("error") or ""),
                    t0=t0,
                    text_lines=[str(res.get("message") or res.get("error") or "")],
                )
        res = core.delete_weight_archive(ROOT, require_weights_ready=True)
        ok = bool(res.get("ok"))
        return _emit_output(
            args,
            command="weights.clean",
            ok=ok,
            exit_code=0 if ok else 1,
            data={**res, "via_hub": False},
            error="" if ok else str(res.get("error") or ""),
            t0=t0,
            text_lines=[str(res.get("message") or res.get("error") or "")],
        )

    pwd = str(getattr(args, "password", "") or "")
    delete_archive = bool(getattr(args, "delete_archive", False))
    info = core.describe_weight_archive(ROOT)
    if not pwd and (not info.get("found") or info.get("encrypted", True)):
        return _emit_output(
            args,
            command="weights.unpack",
            ok=False,
            exit_code=2,
            data={},
            error="请通过 --password 提供加密权重包解压密码（未加密 .zip 可直接省略）",
            t0=t0,
        )
    if _hub_alive(hub):
        ok_h, _, res = _hub_request(
            hub,
            "POST",
            "/api/repair/weights",
            {"password": pwd, "delete_archive": delete_archive},
            timeout=max(60.0, args.timeout),
        )
        if ok_h:
            ok = bool(res.get("ok"))
            return _emit_output(
                args,
                command="weights.unpack",
                ok=ok,
                exit_code=0 if ok else 1,
                data={**res, "via_hub": True},
                error="" if ok else str(res.get("error") or ""),
                t0=t0,
                text_lines=[str(res.get("message") or res.get("error") or "")],
            )
    res = core.unpack_weights(pwd, root=ROOT, delete_archive=delete_archive)
    ok = bool(res.get("ok"))
    return _emit_output(
        args,
        command="weights.unpack",
        ok=ok,
        exit_code=0 if ok else 1,
        data={**res, "via_hub": False},
        error="" if ok else str(res.get("error") or ""),
        t0=t0,
        text_lines=[str(res.get("message") or res.get("error") or "")],
    )


def cmd_agents(args, t0: float) -> int:
    action = getattr(args, "action", "list") or "list"
    cfg = core.load_config()
    if action == "test":
        prov = str(getattr(args, "provider", "") or "").strip().lower()
        if not prov:
            return _emit_output(args, command="agents.test", ok=False, exit_code=2, data={}, error="请指定要测试的 Agent 名称（如 zcode/opencode/workbuddy/doubao/antigravity）", t0=t0)
        res = agent_providers.test_agent_provider(prov, cfg)
        ok = bool(res.get("ok"))
        return _emit_output(args, command="agents.test", ok=ok, exit_code=0 if ok else 1, data=res, error="" if ok else str(res.get("error") or ""), t0=t0, text_lines=[f"{prov}: {'可用 (' + str(res.get('version', '')) + ')' if ok else res.get('error')}"])
    res = agent_providers.detect_all_agents(cfg, deep=bool(getattr(args, "deep", False)), probe_version=bool(getattr(args, "probe_version", False)))
    lines = [f"本机 CLI Agent 探测（{'扩展扫描' if res['deep'] else '快探'} · {res['elapsed_ms']}ms，推荐：{res['recommended']}）："]
    for a in res["list"]:
        st = f"✓ {a['cli']}" if a["available"] else "✗ 未检测到"
        ver = f" [{a['version']}]" if a.get("version") else ""
        lines.append(f"  - {a['id']:12s} ({a['label']}): {st}{ver}")
    return _emit_output(args, command="agents.list", ok=True, exit_code=0, data=res, t0=t0, text_lines=lines)


def cmd_capture(args, t0: float) -> int:
    hub = _hub_url(args)
    target = str(getattr(args, "target", "workbench") or "workbench").lower()
    mode = str(getattr(args, "mode", "auto") or "auto").lower()
    payload = {
        "target": target,
        "mode": mode,
        "page_id": str(getattr(args, "page", "") or ""),
        "item_id": str(getattr(args, "item", "") or ""),
        "selector": str(getattr(args, "selector", "") or ""),
        "crop": getattr(args, "crop", None),
        "with_elements": not bool(getattr(args, "no_elements", False)),
        "som": bool(getattr(args, "som", False)),
        "mirror_client": str(getattr(args, "client_id", "") or ""),
        "review_port": int(urllib.parse.urlparse(str(getattr(args, "review_url", "http://127.0.0.1:8904"))).port or 8904),
        "view": str(getattr(args, "view", "") or ""),
        "work_mode": str(getattr(args, "work_mode", "") or ""),
        "dialog": str(getattr(args, "dialog", "") or ""),
        "expand_arch": "1" if getattr(args, "expand_arch", False) else "",
        "overview": str(getattr(args, "overview", "") or ""),
        "full_page": bool(getattr(args, "full_page", False)),
        "width": int(getattr(args, "width", 1440) or 1440),
        "height": int(getattr(args, "height", 900) or 900),
        "wait_ms": int(getattr(args, "wait_ms", 1200) or 1200),
    }
    out_p = Path(args.out).resolve() if getattr(args, "out", None) else None

    if target == "review" and (mode == "canvas" or (mode == "auto" and not payload["selector"] and not payload["som"])):
        active = core.get_active_batch()
        if not active:
            return _emit_output(args, command="capture", ok=False, exit_code=1, data={}, error="当前没有活跃批次", t0=t0)
        res = capture_mod.capture_review_canvas(
            Path(active["recognize_dir"]),
            core.DEFAULT_BATCHES_ROOT,
            page_id=payload["page_id"],
            item_id=payload["item_id"],
            crop=payload["crop"],
            with_elements=payload["with_elements"],
            out_path=out_p,
        )
    elif _hub_alive(hub) and out_p is None:
        ok_h, _, res = _hub_request(hub, "POST", "/api/capture", payload, timeout=max(25.0, args.timeout))
        if not ok_h and not res.get("ok"):
            return _emit_output(args, command="capture", ok=False, exit_code=1, data=res, error=str(res.get("error") or "截图失败"), t0=t0)
    else:
        url = str(getattr(args, "review_url", "http://127.0.0.1:8904")) if target == "review" else hub
        extra_q = {k: payload[k] for k in ("view", "work_mode", "dialog", "expand_arch", "overview") if payload.get(k)}
        if payload["page_id"]:
            extra_q["page"] = payload["page_id"]
        if payload["item_id"]:
            extra_q["item"] = payload["item_id"]
        res = capture_mod.capture_headless_ui(
            url,
            core.DEFAULT_BATCHES_ROOT,
            target=target,
            mirror_client=payload["mirror_client"],
            selector=payload["selector"],
            crop=payload["crop"],
            width=payload["width"],
            height=payload["height"],
            with_elements=payload["with_elements"],
            som=payload["som"],
            wait_ms=payload["wait_ms"],
            out_path=out_p,
            extra_query=extra_q,
            full_page=payload["full_page"],
        )
    ok = bool(res.get("ok"))
    lines = [f"截图完成：{res.get('path')}（{res.get('width')}x{res.get('height')}，元素 {res.get('elements_count', 0)} 个）"] if ok else [str(res.get("error") or "截图失败")]
    return _emit_output(args, command="capture", ok=ok, exit_code=0 if ok else 1, data=res, error="" if ok else str(res.get("error") or ""), t0=t0, text_lines=lines)


def cmd_ui(args, t0: float) -> int:
    hub = _hub_url(args)
    review_url = str(getattr(args, "review_url", "http://127.0.0.1:8904") or "http://127.0.0.1:8904")
    target = str(getattr(args, "target", "workbench") or "workbench").lower()
    action = str(getattr(args, "action", "state") or "state").lower()

    if action == "state":
        if target == "review":
            ok, _, res = _review_request(review_url, "GET", "/api/ui-state", timeout=min(10.0, args.timeout))
        else:
            ok, _, res = _hub_request(hub, "GET", "/api/ui-state", timeout=min(10.0, args.timeout))
        return _emit_output(args, command="ui.state", ok=ok and bool(res.get("ok")), exit_code=0 if (ok and res.get("ok")) else 1, data=res, error="" if ok else str(res.get("error") or "无法读取界面状态"), t0=t0, text_lines=[json.dumps(res.get("active") or {}, ensure_ascii=False, indent=2)])

    payload = {
        "source": "ai",
        "action": action,
        "target": str(getattr(args, "selector", "") or ""),
        "page_id": str(getattr(args, "page", "") or ""),
        "item_id": str(getattr(args, "item", "") or ""),
        "view": str(getattr(args, "view", "") or ""),
        "label": str(getattr(args, "label", "") or ""),
        "client_id": str(getattr(args, "client_id", "") or ""),
        "force_nav": bool(getattr(args, "force_nav", False)),
    }
    if target == "review":
        ok, _, res = _review_request(review_url, "POST", "/api/ui/command", payload, timeout=min(10.0, args.timeout))
    else:
        ok, _, res = _hub_request(hub, "POST", "/api/ui/command", payload, timeout=min(10.0, args.timeout))
    ok_all = bool(ok and res.get("ok"))
    return _emit_output(args, command=f"ui.{action}", ok=ok_all, exit_code=0 if ok_all else 1, data=res, error="" if ok_all else str(res.get("error") or "投送 UI 指令失败"), t0=t0, text_lines=[f"已向前台 {target} 投送指令：{action} {payload['target'] or payload['item_id'] or payload['page_id'] or payload['view']}"])
