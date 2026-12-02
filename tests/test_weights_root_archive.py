# -*- coding: utf-8 -*-
"""根目录权重压缩包（.7z / .zip）扫描、校验、安全解压、可选删除与前后端契约测试。"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def _load_dl_module():
    p = ROOT / "scripts" / "download_weights.py"
    spec = importlib.util.spec_from_file_location("_test_dl_weights", str(p))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_weight_zip(
    zip_path: Path,
    *,
    prefix: str = "models/",
    include_all: bool = True,
    extra_files: dict[str, bytes] | None = None,
) -> None:
    files = {
        "orient/orient_page.pt": b"orient-dummy-bytes",
        "m1/m1.pt": b"m1-dummy-bytes",
        "m2/m2.pt": b"m2-dummy-bytes",
        "m3/m3.pt": b"m3-dummy-bytes",
        "cnn/choice.pt": b"choice-dummy-bytes",
    }
    if not include_all:
        files.pop("m3/m3.pt")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, data in files.items():
            zf.writestr(f"{prefix}{rel}", data)
        if extra_files:
            for name, data in extra_files.items():
                zf.writestr(name, data)


def _seed_paddle_placeholders(root: Path) -> None:
    pdir = root / "models" / "pretrained" / "PP-OCRv6_medium_rec_onnx"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "inference.onnx").write_bytes(b"onnx-placeholder")
    (pdir / "inference.yml").write_text("Character: []\n", encoding="utf-8")


class WeightsRootArchiveTests(unittest.TestCase):
    def setUp(self):
        self.dl = _load_dl_module()
        from apps.workbench import core_env, updater
        self.core_env = core_env
        self.updater = updater

    def test_manifest_moved_to_scripts_and_legacy_dir_removed(self):
        self.assertTrue((ROOT / "scripts" / "weights_manifest.json").is_file())
        self.assertFalse((ROOT / "weights" / "manifest.json").exists())
        self.assertFalse((ROOT / "weights" / "SHA256SUMS.txt").exists())

        manifest = self.dl.load_manifest(ROOT)
        self.assertEqual(manifest.get("archive"), "autograde_weights_v20261127.7z")
        self.assertEqual(len(str(manifest.get("archive_sha256") or "")), 64)
        self.assertIn("m3", manifest.get("deployment") or {})
        self.assertIn("paddle_ocr", manifest.get("official_pretrained") or {})

    def test_find_archive_prefers_root_ignores_source_zip_and_falls_back_legacy(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 源码 ZIP（无 models/ 且名称像源码包）绝不能误识别为权重包
            src_zip = root / "my_first_project-main.zip"
            with zipfile.ZipFile(src_zip, "w") as zf:
                zf.writestr("my_first_project-main/README.md", b"hello")
                zf.writestr("my_first_project-main/apps/workbench/server.py", b"print(1)")
            self.assertIsNone(self.dl.find_weight_archive(root))

            # 无关普通 ZIP（哪怕不叫 my_first_project）也不应被误识别
            misc_zip = root / "notes_backup.zip"
            with zipfile.ZipFile(misc_zip, "w") as zf:
                zf.writestr("docs/note.txt", b"hello")
            self.assertIsNone(self.dl.find_weight_archive(root))

            # 向后兼容旧 weights/ 目录
            legacy_dir = root / "weights"
            legacy_dir.mkdir(parents=True, exist_ok=True)
            legacy_zip = legacy_dir / "old_weights.zip"
            _make_weight_zip(legacy_zip)
            self.assertEqual(self.dl.find_weight_archive(root), legacy_zip)

            # 根目录放入任意命名的有效权重 .zip 时，根目录优先于旧 weights/
            root_zip = root / "custom_bundle_2026.zip"
            _make_weight_zip(root_zip)
            self.assertEqual(self.dl.find_weight_archive(root), root_zip)

            # 根目录存在官方名 .7z 时优先级最高
            official_7z = root / "autograde_weights_v20261127.7z"
            official_7z.write_bytes(b"fake-7z")
            self.assertEqual(self.dl.find_weight_archive(root), official_7z)

    def test_root_zip_unpack_keep_by_default_and_optional_delete(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _seed_paddle_placeholders(root)
            # 故意在 zip 里加一层外包目录 + 混入非 models 文件，验证自动剥离且不覆盖代码
            zpath = root / "autograde_weights_pack.zip"
            _make_weight_zip(
                zpath,
                prefix="autograde_release/models/",
                extra_files={"autograde_release/config.json": b'{"hijack": true}'},
            )

            # 默认不删除原压缩包，且未加密 ZIP 允许密码留空
            res_keep = self.core_env.unpack_weights("", root=root, delete_archive=False)
            self.assertTrue(res_keep["ok"], res_keep)
            self.assertFalse(res_keep["deleted_archive"])
            self.assertTrue(zpath.is_file())
            self.assertFalse((root / "config.json").exists())
            self.assertTrue((root / "models" / "m3" / "m3.pt").is_file())
            self.assertTrue((root / "models" / "cnn" / "choice.pt").is_file())

            # 再用 delete_archive=True 解压，校验通过后自动删除
            res_del = self.core_env.unpack_weights("", root=root, delete_archive=True)
            self.assertTrue(res_del["ok"], res_del)
            self.assertTrue(res_del["deleted_archive"])
            self.assertEqual(res_del["deleted_files"], ["autograde_weights_pack.zip"])
            self.assertFalse(zpath.exists())

    def test_zip_direct_model_subdirs_and_path_traversal_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _seed_paddle_placeholders(root)
            # 直接打包 orient/m1/m2/m3/cnn（少了 models/ 顶层）也应自动归入 models/
            z_direct = root / "weights_direct.zip"
            _make_weight_zip(z_direct, prefix="")
            res = self.core_env.unpack_weights("", root=root, delete_archive=False)
            self.assertTrue(res["ok"], res)
            self.assertTrue((root / "models" / "orient" / "orient_page.pt").is_file())
            self.assertTrue((root / "models" / "m1" / "m1.pt").is_file())

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _seed_paddle_placeholders(root)
            z_evil = root / "weights_evil.zip"
            _make_weight_zip(z_evil, prefix="models/", extra_files={"../escape.txt": b"boom"})
            res = self.core_env.unpack_weights("", root=root, delete_archive=True)
            self.assertFalse(res["ok"])
            # 失败时绝不删除原压缩包，也不在外部写入越权文件
            self.assertTrue(z_evil.is_file())
            self.assertFalse((root.parent / "escape.txt").exists())

    def test_incomplete_archive_or_sha256_mismatch_never_deletes_archive(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _seed_paddle_placeholders(root)
            # 缺少 m3.pt 的不完整包，即便勾选 delete_archive=True 也必须失败并保留压缩包
            z_inc = root / "weights_incomplete.zip"
            _make_weight_zip(z_inc, include_all=False)
            res = self.core_env.unpack_weights("", root=root, delete_archive=True)
            self.assertFalse(res["ok"])
            self.assertIn("models/m3/m3.pt", res["error"])
            self.assertTrue(z_inc.is_file())

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _seed_paddle_placeholders(root)
            # 官方名 .7z 但 SHA256 不匹配：解压前即拦截，绝不删包
            bad_7z = root / "autograde_weights_v20261127.7z"
            bad_7z.write_bytes(b"corrupted-official-7z-content")
            res = self.core_env.unpack_weights("anypwd", root=root, delete_archive=True)
            self.assertFalse(res["ok"])
            self.assertIn("SHA256", res["error"])
            self.assertTrue(bad_7z.is_file())

    def test_delete_weight_archive_guard_and_legacy_dir_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            legacy_dir = root / "weights"
            legacy_dir.mkdir(parents=True, exist_ok=True)
            legacy_zip = legacy_dir / "autograde_weights_test.zip"
            _make_weight_zip(legacy_zip)

            # 权重尚未解压就绪时，事后清理接口必须拒绝删除
            blocked = self.core_env.delete_weight_archive(root, require_weights_ready=True)
            self.assertFalse(blocked["ok"])
            self.assertTrue(legacy_zip.is_file())

            # 解压（不自动删）后，再调用独立清理 -> 删除文件并顺手清理空 weights/ 目录
            _seed_paddle_placeholders(root)
            unp = self.core_env.unpack_weights("", root=root, delete_archive=False)
            self.assertTrue(unp["ok"], unp)
            self.assertTrue(legacy_zip.is_file())

            cleaned = self.core_env.delete_weight_archive(root, require_weights_ready=True)
            self.assertTrue(cleaned["ok"], cleaned)
            self.assertTrue(cleaned["deleted"])
            self.assertFalse(legacy_zip.exists())
            self.assertFalse(legacy_dir.exists())

    def test_real_7z_encrypted_unpack_and_optional_delete(self):
        seven_zip = self.dl.find_7z()
        if not seven_zip:
            self.skipTest("本机未安装 7-Zip，跳过真实加密 .7z 集成测试")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _seed_paddle_placeholders(root)
            stage = root / "_build_src"
            for _, rel in self.dl.REQUIRED_SELF_TRAINED_WEIGHTS:
                p = stage / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(f"7z-data-{rel}".encode("utf-8"))
            arch = root / "custom_encrypted_weights.7z"
            proc = subprocess.run(
                [seven_zip, "a", "-t7z", "-mhe=on", "-psecret123", str(arch), str(stage / "models")],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

            # 1. 空密码必须失败且保留压缩包
            r_empty = self.core_env.unpack_weights("", root=root, delete_archive=True)
            self.assertFalse(r_empty["ok"])
            self.assertTrue(arch.is_file())

            # 2. 错误密码必须失败且保留压缩包
            r_wrong = self.core_env.unpack_weights("wrong_pwd", root=root, delete_archive=True)
            self.assertFalse(r_wrong["ok"])
            self.assertTrue(arch.is_file())

            # 3. 正确密码 + delete_archive=False 解压成功并保留压缩包
            r_keep = self.core_env.unpack_weights("secret123", root=root, delete_archive=False)
            self.assertTrue(r_keep["ok"], r_keep)
            self.assertFalse(r_keep["deleted_archive"])
            self.assertTrue(arch.is_file())
            self.assertEqual((root / "models" / "m2" / "m2.pt").read_bytes(), b"7z-data-models/m2/m2.pt")

            # 4. 正确密码 + delete_archive=True 解压成功并删除压缩包
            r_del = self.core_env.unpack_weights("secret123", root=root, delete_archive=True)
            self.assertTrue(r_del["ok"], r_del)
            self.assertTrue(r_del["deleted_archive"])
            self.assertFalse(arch.exists())

    def test_http_routes_unpack_and_delete_archive(self):
        from apps.workbench import server as wb_server

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            batches_root = root / "batches"
            batches_root.mkdir(parents=True, exist_ok=True)
            _seed_paddle_placeholders(root)
            zpath = root / "autograde_weights_http.zip"
            _make_weight_zip(zpath)

            state = wb_server.WorkbenchState(root=root, batches_root=batches_root)
            handler_cls = wb_server.make_handler(state)
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            port = httpd.server_address[1]
            th = threading.Thread(target=httpd.serve_forever, daemon=True)
            th.start()
            try:
                base = f"http://127.0.0.1:{port}"

                def _post(path: str, payload: dict) -> tuple[int, dict]:
                    req = urllib.request.Request(
                        base + path,
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=15) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read().decode("utf-8"))

                # 未解压前调用 delete-archive 必须返回 400 保护压缩包
                code0, body0 = _post("/api/repair/weights/delete-archive", {})
                self.assertEqual(code0, 400)
                self.assertFalse(body0["ok"])
                self.assertTrue(zpath.is_file())

                # 先以 delete_archive=False 解压 -> 保留压缩包
                code1, body1 = _post("/api/repair/weights", {"password": "", "delete_archive": False})
                self.assertEqual(code1, 200, body1)
                self.assertTrue(body1["ok"])
                self.assertFalse(body1["deleted_archive"])
                self.assertTrue(zpath.is_file())

                # 再调用独立清理路由 -> 200 成功删除压缩包
                code2, body2 = _post("/api/repair/weights/delete-archive", {})
                self.assertEqual(code2, 200, body2)
                self.assertTrue(body2["ok"])
                self.assertTrue(body2["deleted"])
                self.assertFalse(zpath.exists())
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_updater_detects_scripts_weights_manifest_changes(self):
        summary = self.updater._summarize_changed_files(["scripts/weights_manifest.json", "README.md"])
        self.assertTrue(summary["weights_changed"])
        summary2 = self.updater._summarize_changed_files(["README.md"])
        self.assertFalse(summary2["weights_changed"])

    def test_frontend_contract_for_optional_delete_and_root_hint(self):
        html = (ROOT / "apps" / "workbench" / "index.html").read_text(encoding="utf-8")
        ov_js = (ROOT / "apps" / "workbench" / "static" / "overview.js").read_text(encoding="utf-8")
        ck_js = (ROOT / "apps" / "workbench" / "static" / "check_env.js").read_text(encoding="utf-8")

        self.assertIn('id="pwdArchiveHint"', html)
        self.assertIn('id="pwdDeleteArchive"', html)
        self.assertIn('id="btnCleanWeightArchive"', html)
        self.assertIn("delete_archive", ov_js)
        self.assertIn("/api/repair/weights/delete-archive", ov_js)
        self.assertIn("btnCleanWeightArchive", ck_js)


if __name__ == "__main__":
    unittest.main()
