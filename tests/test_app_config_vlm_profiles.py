# -*- coding: utf-8 -*-
"""统一明文 config.json 配置中心、多 VLM 档案管理、任务冻结快照与运行中 409 防热切锁单元测试。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine import app_config  # noqa: E402
from engine import vlm_client  # noqa: E402
from apps.workbench import core, server as wb_serve, updater  # noqa: E402


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {"raw": body}
        return exc.code, parsed


class TestAppConfigAndMultiVlm(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_auto_migration_from_legacy_dotenv_workbench_and_version(self):
        iso = self.work / "legacy_repo"
        (iso / "batches").mkdir(parents=True)
        # 构造旧三件套：带 BOM 的 .env + batches/workbench_config.json + .app_version.json
        (iso / ".env").write_bytes(
            b"\xef\xbb\xbfVLM_PROVIDER=mimo\nVLM_MODEL=mimo-v2.6-pro\nVLM_API_KEY=sk-mimo-legacy-123456\nCUSTOM_FLAG=hello\n"
        )
        (iso / "batches" / "workbench_config.json").write_text(
            json.dumps({
                "work_mode": "iteration",
                "infer_device": "cuda:0",
                "yolo_batch": 6,
                "api_concurrency": 8,
                "filter_unmatched_m3": True,
                "ai_helper_provider": "zcode",
                "ai_default_screenshot": True,
                "dismissed_env_warnings": {"compat_numpy": "v2.4"},
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        (iso / ".app_version.json").write_text(
            json.dumps({
                "sha": "a" * 40,
                "short": "aaaaaaa",
                "source": "archive_meta",
                "mode": "zip",
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        # 首次读取自动迁移并落盘到 config.json
        cfg = app_config.load_app_config(iso)
        cfg_file = iso / "config.json"
        self.assertTrue(cfg_file.is_file())
        self.assertEqual(cfg["vlm"]["active"], "mimo")
        self.assertEqual(cfg["vlm"]["profiles"]["mimo"]["model"], "mimo-v2.6-pro")
        self.assertEqual(cfg["vlm"]["profiles"]["mimo"]["api_key"], "sk-mimo-legacy-123456")
        self.assertEqual(cfg["recognition"]["infer_device"], "cuda:0")
        self.assertEqual(cfg["recognition"]["yolo_batch"], 6)
        self.assertEqual(cfg["recognition"]["api_concurrency"], 8)
        self.assertTrue(cfg["recognition"]["filter_unmatched_m3"])
        self.assertEqual(cfg["workbench"]["work_mode"], "iteration")
        self.assertEqual(cfg["workbench"]["dismissed_env_warnings"], {"compat_numpy": "v2.4"})
        self.assertEqual(cfg["ai_helper"]["provider"], "zcode")
        self.assertTrue(cfg["ai_helper"]["default_screenshot"])
        self.assertEqual(cfg["version"]["sha"], "a" * 40)
        self.assertEqual(cfg.get("extra_env", {}).get("CUSTOM_FLAG"), "hello")

        # 确认扁平视图向后兼容，且未显式设置的 memory_crops 不被强塞入
        flat = core.load_config(iso / "batches")
        self.assertEqual(flat["work_mode"], "iteration")
        self.assertEqual(flat["api_concurrency"], 8)
        self.assertNotIn("memory_crops", flat)

        # updater 读取 version 元数据直接命中 config.json["version"]
        ver = updater._read_version_meta(iso)
        self.assertEqual(ver["sha"], "a" * 40)

    def test_multi_vlm_profiles_crud_and_frozen_env_snapshot(self):
        iso = self.work / "multi_vlm"
        iso.mkdir(parents=True)

        # 保存两份明文 Key 档案
        r1 = app_config.upsert_vlm_profile(
            profile_id="doubao_main",
            label="豆包主力",
            provider="doubao",
            model="doubao-seed-2-1-lite-260915",
            api_key="ark-real-key-11112222",
            activate=True,
            root=iso,
        )
        self.assertTrue(r1["ok"], r1)
        r2 = app_config.upsert_vlm_profile(
            profile_id="mimo_fast",
            label="小米备用",
            provider="mimo",
            model="mimo-v2.6-flash",
            api_key="sk-mimo-real-99998888",
            activate=False,
            root=iso,
        )
        self.assertTrue(r2["ok"], r2)

        # 确认磁盘 config.json 明文存了两份 Key，而 safe 视图只返回脱敏掩码
        raw_disk = json.loads((iso / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(raw_disk["vlm"]["active"], "doubao_main")
        self.assertEqual(raw_disk["vlm"]["profiles"]["doubao_main"]["api_key"], "ark-real-key-11112222")
        self.assertEqual(raw_disk["vlm"]["profiles"]["mimo_fast"]["api_key"], "sk-mimo-real-99998888")

        safe = app_config.list_vlm_profiles_safe(iso)
        safe_txt = json.dumps(safe, ensure_ascii=False)
        self.assertNotIn("ark-real-key-11112222", safe_txt)
        self.assertNotIn("sk-mimo-real-99998888", safe_txt)
        self.assertEqual(safe["active"], "doubao_main")

        # 留空 api_key 更新模型名时，保留该档案原密钥
        r2_upd = app_config.upsert_vlm_profile(
            profile_id="mimo_fast",
            label="小米高配",
            provider="mimo",
            model="mimo-v2.6-pro",
            api_key="",
            activate=False,
            root=iso,
        )
        self.assertTrue(r2_upd["ok"], r2_upd)
        resolved_mimo = vlm_client.load_vlm_config(iso, profile_id="mimo_fast")
        self.assertEqual(resolved_mimo["model"], "mimo-v2.6-pro")
        self.assertEqual(resolved_mimo["api_key"], "sk-mimo-real-99998888")

        # 冻结快照环境变量：即使中途改了磁盘 active 档案，子进程也绝不串模型
        frozen_env = app_config.freeze_vlm_env(resolved_mimo, base_env={})
        app_config.select_vlm_profile("doubao_main", root=iso)
        with mock.patch.dict(os.environ, frozen_env, clear=False):
            loaded_in_child = vlm_client.load_vlm_config(iso)
            self.assertTrue(loaded_in_child["frozen"])
            self.assertEqual(loaded_in_child["profile_id"], "mimo_fast")
            self.assertEqual(loaded_in_child["model"], "mimo-v2.6-pro")
            self.assertEqual(loaded_in_child["api_key"], "sk-mimo-real-99998888")

        # 计算本地代码 SHA-256 时 config.json 变动绝不影响哈希
        (iso / "hello.py").write_text("A = 1\n", encoding="utf-8")
        h1 = updater.compute_local_code_sha256(iso)
        app_config.select_vlm_profile("mimo_fast", root=iso)
        h2 = updater.compute_local_code_sha256(iso)
        self.assertEqual(h1, h2)

        # 删除档案与最后一个档案保护
        app_config.delete_vlm_profile("doubao", root=iso)
        del_r = app_config.delete_vlm_profile("doubao_main", root=iso)
        self.assertTrue(del_r["ok"])
        last_del = app_config.delete_vlm_profile("mimo_fast", root=iso)
        self.assertFalse(last_del["ok"])

    def test_hub_409_lock_forbids_hot_switch_while_tasks_running(self):
        iso = self.work / "hub_lock_repo"
        iso.mkdir(parents=True)
        iso_batches = iso / "batches"
        app_config.upsert_vlm_profile(
            profile_id="doubao",
            label="豆包主力",
            provider="doubao",
            model="doubao-seed-2-1-lite-260915",
            api_key="ark-key-primary-1234",
            activate=True,
            root=iso,
        )
        app_config.upsert_vlm_profile(
            profile_id="mimo",
            label="小米备用",
            provider="mimo",
            model="mimo-v2.6-flash",
            api_key="sk-key-backup-5678",
            activate=False,
            root=iso,
        )

        state = wb_serve.WorkbenchState(root=iso, batches_root=iso_batches, port=0)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), wb_serve.make_handler(state))
        port = srv.server_address[1]
        state.port = port
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{port}"
        try:
            # 1) 空闲时可以自由切换模型
            code, res = _http_json(f"{base}/api/vlm/select", "POST", {"profile_id": "mimo"})
            self.assertEqual(code, 200, res)
            self.assertEqual(res["config"]["active"], "mimo")

            code, ov = _http_json(f"{base}/api/overview")
            self.assertEqual(code, 200)
            self.assertEqual(ov["vlm"]["active"], "mimo")
            self.assertFalse(ov["vlm_lock"]["locked"])

            # 2) 模拟识别流水线运行中 -> 严禁热切（409 Conflict）
            with state._lock:
                state.pipeline_job["running"] = True
                state.pipeline_job["kind"] = "recognize"
                state.pipeline_job["batch_id"] = "batch_demo"
                state.pipeline_job["vlm_profile"] = {"id": "mimo", "label": "小米备用", "model": "mimo-v2.6-flash"}

            # 2a) POST /api/vlm/select 必须返回 409
            code, res = _http_json(f"{base}/api/vlm/select", "POST", {"profile_id": "doubao"})
            self.assertEqual(code, 409, res)
            self.assertTrue(res.get("locked"))

            # 2b) POST /api/vlm/config 尝试激活切换或修改运行中档案必须返回 409
            code, res = _http_json(f"{base}/api/vlm/config", "POST", {
                "profile_id": "doubao",
                "provider": "doubao",
                "model": "doubao-seed-2-1-lite-260915",
                "activate": True,
            })
            self.assertEqual(code, 409, res)
            code, res = _http_json(f"{base}/api/vlm/config", "POST", {
                "profile_id": "mimo",
                "provider": "mimo",
                "model": "mimo-v2.6-pro",
                "activate": False,
            })
            self.assertEqual(code, 409, res)

            # 2c) 运行中允许仅保存一个非当前运行中的备用档案（不激活、不改运行态）
            code, res = _http_json(f"{base}/api/vlm/config", "POST", {
                "profile_id": "qwen_standby",
                "label": "通义备用",
                "provider": "qwen",
                "model": "qwen-vl-max",
                "api_key": "sk-qwen-standby-0000",
                "activate": False,
            })
            self.assertEqual(code, 200, res)
            self.assertEqual(res["config"]["active"], "mimo")

            # 2d) 运行中禁止删除当前运行中的档案（409），允许删除非运行备用档案
            code, res = _http_json(f"{base}/api/vlm/profile/delete", "POST", {"profile_id": "mimo"})
            self.assertEqual(code, 409, res)
            code, res = _http_json(f"{base}/api/vlm/profile/delete", "POST", {"profile_id": "qwen_standby"})
            self.assertEqual(code, 200, res)

            # 2e) 运行中禁止通过 /api/config/import 修改 VLM（409）
            code, res = _http_json(f"{base}/api/config/import", "POST", {
                "vlm": {"provider": "doubao", "model": "doubao-x", "api_key": "ark-hack"},
            })
            self.assertEqual(code, 409, res)

            # 3) 流水线结束后解锁 -> 立刻恢复可切换
            with state._lock:
                state.pipeline_job["running"] = False

            code, res = _http_json(f"{base}/api/vlm/select", "POST", {"profile_id": "doubao"})
            self.assertEqual(code, 200, res)
            self.assertEqual(res["config"]["active"], "doubao")

            # 4) 验证答案流式解析 track_schema_parse 区间也会触发 409 锁并在退出时自动解锁
            with state.track_schema_parse({"id": "doubao", "label": "豆包主力", "model": "doubao-seed-2-1-lite-260915"}):
                code, res = _http_json(f"{base}/api/vlm/select", "POST", {"profile_id": "mimo"})
                self.assertEqual(code, 409, res)
            code, res = _http_json(f"{base}/api/vlm/select", "POST", {"profile_id": "mimo"})
            self.assertEqual(code, 200, res)
        finally:
            state.shutdown_all()
            srv.shutdown()
            srv.server_close()

    def test_frontend_multi_vlm_contract(self):
        html = (ROOT / "apps" / "workbench" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "apps" / "workbench" / "static" / "vlm_modal.js").read_text(encoding="utf-8")
        for elem_id in (
            'id="vlmQuickSelect"',
            'id="ingestVlmSelect"',
            'id="overviewVlmSelect"',
            'id="vlmProfileList"',
            'id="vlmLockBanner"',
            'id="btnAddVlmProfile"',
            'id="btnSaveVlmOnly"',
            'id="btnDeleteVlmProfile"',
        ):
            self.assertIn(elem_id, html)
        self.assertIn("/api/vlm/select", js)
        self.assertIn("/api/vlm/profile/delete", js)
        self.assertIn("syncVlmSwitchers", js)

    def test_distill_config_defaults_presets_and_no_base64_guard(self):
        iso = self.work / "distill_cfg_repo"
        iso.mkdir(parents=True)

        # 默认配置须为带参考图 + 仅异常区 + 开启网格与大题号锚点
        d0 = app_config.get_distill_config(root=iso)
        self.assertEqual(d0["default_input_mode"], "with_ref")
        self.assertTrue(d0["use_grid"])
        self.assertTrue(d0["use_yolo_qno_anchor"])
        self.assertEqual(d0["default_scope"], "defective_only")

        # 尝试塞入 data:image base64 到 ref_library 时必须被自动拦截过滤
        saved = app_config.save_distill_config({
            "default_input_mode": "prompt_only",
            "max_cost_cny": 8.5,
            "ref_library": {
                "m3": [
                    {"id": "custom:demo_1", "rel_path": "_distill_refs/m3/demo_1.jpg", "label": "物理示例"},
                    "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQ==",
                ]
            },
        }, root=iso)
        self.assertEqual(saved["default_input_mode"], "prompt_only")
        self.assertAlmostEqual(saved["max_cost_cny"], 8.5)
        self.assertEqual(len(saved["ref_library"]["m3"]), 1)
        self.assertEqual(saved["ref_library"]["m3"][0]["id"], "custom:demo_1")

        # 模板保存、导出/导入与删除
        app_config.save_distill_preset("物理补大题框", {
            "input_mode": "with_ref",
            "use_grid": True,
            "tree": {"m3": {"engine": "vlm_api", "classes": [5], "scope": "defective_only"}},
        }, root=iso)
        d1 = app_config.get_distill_config(root=iso)
        self.assertIn("物理补大题框", d1["presets"])
        self.assertEqual(d1["presets"]["物理补大题框"]["tree"]["m3"]["classes"], [5])

        bundle = app_config.export_config_bundle(root=iso)
        self.assertIn("distill", bundle)
        iso2 = self.work / "distill_cfg_import"
        iso2.mkdir(parents=True)
        imp = app_config.import_config_bundle(bundle, root=iso2)
        self.assertTrue(imp["ok"])
        d2 = app_config.get_distill_config(root=iso2)
        self.assertEqual(d2["default_input_mode"], "prompt_only")
        self.assertIn("物理补大题框", d2["presets"])

        app_config.delete_distill_preset("物理补大题框", root=iso)
        self.assertNotIn("物理补大题框", app_config.get_distill_config(root=iso)["presets"])


if __name__ == "__main__":
    unittest.main()
