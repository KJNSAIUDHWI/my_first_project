# -*- coding: utf-8 -*-
"""桌面容器同窗导航与返回按钮、Word(.doc/.docx)标准答案解析、Git/ZIP 双通道一键获取更新单元测试。"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from PIL import Image

from apps.workbench import desktop_shell, server as wb_server, updater
from engine import exam_schema


def _build_sample_docx(path: Path, *, include_image: bool = True, include_tiny_icon: bool = True) -> None:
    """用纯标准库构造包含段落、选择题表格、OMML 公式与内嵌图片的合法 .docx 文件。"""
    doc_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">
  <w:body>
    <w:p>
      <w:r><w:t>2026年九年级物理期中标准答案</w:t></w:r>
    </w:p>
    <w:tbl>
      <w:tr>
        <w:tc><w:p><w:r><w:t>题号</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>1</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>2</w:t></w:r></w:p></w:tc>
      </w:tr>
      <w:tr>
        <w:tc><w:p><w:r><w:t>答案</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>A</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>BD</w:t></w:r></w:p></w:tc>
      </w:tr>
    </w:tbl>
    <w:p>
      <w:r><w:t>13. 密度公式 </w:t></w:r>
      <m:oMath>
        <m:f>
          <m:num><m:r><m:t>m</m:t></m:r></m:num>
          <m:den><m:r><m:t>V</m:t></m:r></m:den>
        </m:f>
      </m:oMath>
      <w:r><w:t> ，速度平方 </w:t></w:r>
      <m:oMath>
        <m:sSup>
          <m:e><m:r><m:t>v</m:t></m:r></m:e>
          <m:sup><m:r><m:t>2</m:t></m:r></m:sup>
        </m:sSup>
      </m:oMath>
      <w:r><w:t> ，根式 </w:t></w:r>
      <m:oMath>
        <m:rad>
          <m:e><m:r><m:t>2gh</m:t></m:r></m:e>
        </m:rad>
      </m:oMath>
    </w:p>
  </w:body>
</w:document>
"""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
        if include_image:
            buf = io.BytesIO()
            Image.new("RGB", (180, 90), (245, 240, 230)).save(buf, format="PNG")
            zf.writestr("word/media/image1.png", buf.getvalue())
        if include_tiny_icon:
            buf2 = io.BytesIO()
            Image.new("RGB", (12, 12), (0, 0, 0)).save(buf2, format="PNG")
            zf.writestr("word/media/tiny_icon.png", buf2.getvalue())


class TestDesktopShellAndBackButtons(unittest.TestCase):
    def test_desktop_bridge_navigate_validates_and_loads_in_window(self):
        bridge = desktop_shell.DesktopBridge(desktop_shell.ROOT)
        bad = bridge.navigate("javascript:alert(1)")
        self.assertFalse(bad["ok"])
        no_win = bridge.navigate("http://127.0.0.1:8904/")
        self.assertFalse(no_win["ok"])

        loaded = []

        class _FakeWin:
            def load_url(self, u):
                loaded.append(u)

        bridge.window = _FakeWin()
        ok = bridge.navigate("http://127.0.0.1:8904/?wb_port=8888")
        self.assertTrue(ok["ok"])
        self.assertEqual(loaded, ["http://127.0.0.1:8904/?wb_port=8888"])

    def test_launcher_and_subapps_have_in_window_nav_and_back_buttons(self):
        root = desktop_shell.ROOT
        cs = (root / "apps" / "workbench" / "launcher.cs").read_text(encoding="utf-8")
        self.assertIn("IsLocalWorkbenchUrl", cs)
        self.assertIn('string.Equals(method, "navigate"', cs)
        self.assertIn("自动改卷工作台.exe.old", cs)

        ov_js = (root / "apps" / "workbench" / "static" / "overview.js").read_text(encoding="utf-8")
        self.assertIn("navigateInShell(url)", ov_js)
        self.assertIn("data-open-task-ext", ov_js)
        self.assertIn("wb_port", ov_js)

        tr_js = (root / "apps" / "workbench" / "static" / "train.js").read_text(encoding="utf-8")
        self.assertIn("navigateInShell(url)", tr_js)

        for rel in (
            "apps/review/index.html",
            "apps/annotator/index.html",
            "apps/train_monitor/index.html",
            "apps/choice_review/server.py",
        ):
            txt = (root / rel).read_text(encoding="utf-8")
            self.assertIn("btnBackWorkbench", txt, f"缺少返回工作台按钮：{rel}")


class TestWordAnswerExtraction(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_docx_xml_fallback_extracts_text_tables_omml_and_media_images(self):
        docx_p = self.work / "physics_answer.docx"
        _build_sample_docx(docx_p, include_image=True, include_tiny_icon=True)

        manifest = exam_schema.extract_answer_source(
            docx_p,
            self.work / "out_fallback",
            word_converter=lambda src, out_pdf: (False, ""),
        )
        self.assertEqual(manifest["ext"], ".docx")
        self.assertEqual(manifest["conversion_method"], "docx_xml_fallback")
        # 过滤掉 12x12 装饰小图，保留 180x90 有效内嵌图
        self.assertEqual(len(manifest["rendered_images"]), 1)
        self.assertTrue(Path(manifest["rendered_images"][0]).is_file())
        txt = Path(manifest["extracted_text_file"]).read_text(encoding="utf-8")
        self.assertIn("2026年九年级物理期中标准答案", txt)
        self.assertIn("1 | 2", txt)
        self.assertIn("A | BD", txt)
        self.assertIn(r"$\frac{m}{V}$", txt)
        self.assertIn("$v^{2}$", txt)
        self.assertIn(r"$\sqrt{2gh}$", txt)

    def test_word_converted_to_pdf_uses_pymupdf_render_pipeline(self):
        import fitz

        doc_p = self.work / "math_answer.doc"
        doc_p.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1fake_ole2")

        def _fake_word_to_pdf(src: Path, out_pdf: Path):
            pdf = fitz.open()
            page = pdf.new_page(width=400, height=560)
            page.insert_text((36, 64), "1. C  2. AD  13. 2.5m/s", fontsize=14)
            pdf.save(str(out_pdf))
            pdf.close()
            return True, "word_com"

        manifest = exam_schema.extract_answer_source(
            doc_p,
            self.work / "out_pdf",
            word_converter=_fake_word_to_pdf,
        )
        self.assertEqual(manifest["conversion_method"], "word_com")
        self.assertEqual(manifest["page_count"], 1)
        self.assertEqual(len(manifest["rendered_images"]), 1)
        self.assertTrue(Path(manifest["rendered_images"][0]).is_file())
        txt = Path(manifest["extracted_text_file"]).read_text(encoding="utf-8")
        self.assertIn("2.5m/s", txt)

    def test_fake_doc_zip_or_html_falls_back_gracefully_and_binary_doc_raises_clear_hint(self):
        # 1) 实际是 docx 但扩展名写成 .doc
        zip_doc = self.work / "disguised.doc"
        _build_sample_docx(zip_doc, include_image=False, include_tiny_icon=False)
        m1 = exam_schema.extract_answer_source(
            zip_doc,
            self.work / "out_disguised",
            word_converter=lambda src, out_pdf: (False, ""),
        )
        self.assertEqual(m1["conversion_method"], "docx_xml_fallback")
        self.assertIn("2026年九年级物理期中标准答案", m1["text_preview"])

        # 2) 网页导出 HTML 但后缀写成 .doc
        html_doc = self.work / "web_export.doc"
        html_doc.write_text("<html><body><p>1. B</p><p>2. AC</p></body></html>", encoding="utf-8")
        m2 = exam_schema.extract_answer_source(
            html_doc,
            self.work / "out_html",
            word_converter=lambda src, out_pdf: (False, ""),
        )
        self.assertEqual(m2["conversion_method"], "doc_html_fallback")
        self.assertIn("1. B", m2["text_preview"])

        # 3) 真二进制 OLE2 .doc 且无 Office 环境 -> 明确中文引导
        bin_doc = self.work / "legacy.doc"
        bin_doc.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 128)
        with self.assertRaises(ValueError) as ctx:
            exam_schema.extract_answer_source(
                bin_doc,
                self.work / "out_bin",
                word_converter=lambda src, out_pdf: (False, ""),
            )
        self.assertIn("另存为 .docx / .pdf", str(ctx.exception))


class TestUpdaterGitAndZip(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return proc.stdout.strip()

    def test_git_mode_check_dirty_guard_stash_and_fast_forward(self):
        if not shutil.which("git"):
            self.skipTest("git not installed")
        origin = self.work / "origin.git"
        origin.mkdir()
        self._git(origin, "init", "--bare", "-b", "main")

        seed = self.work / "seed"
        seed.mkdir()
        self._git(seed, "init", "-b", "main")
        self._git(seed, "config", "user.email", "test@example.com")
        self._git(seed, "config", "user.name", "Tester")
        (seed / "app.py").write_text("VERSION = 1\n", encoding="utf-8")
        (seed / "requirements.txt").write_text("pillow\n", encoding="utf-8")
        self._git(seed, "add", ".")
        self._git(seed, "commit", "-m", "init v1")
        self._git(seed, "remote", "add", "origin", str(origin))
        self._git(seed, "push", "-u", "origin", "main")

        local = self.work / "local_repo"
        subprocess.run(["git", "clone", "-b", "main", str(origin), str(local)], check=True, capture_output=True)
        self._git(local, "config", "user.email", "test@example.com")
        self._git(local, "config", "user.name", "Tester")

        # 远端推进 2 个提交，含 requirements.txt 变更
        (seed / "app.py").write_text("VERSION = 2\n", encoding="utf-8")
        self._git(seed, "commit", "-am", "feat: upgrade to v2")
        (seed / "requirements.txt").write_text("pillow\npymupdf\n", encoding="utf-8")
        self._git(seed, "commit", "-am", "chore: add pymupdf dependency")
        self._git(seed, "push", "origin", "main")

        chk = updater.check_for_updates(local, fetch=True, branch="main")
        self.assertTrue(chk["ok"])
        self.assertEqual(chk["mode"], "git")
        self.assertTrue(chk["has_update"])
        self.assertEqual(chk["behind_count"], 2)
        self.assertEqual(len(chk["commits"]), 2)
        self.assertTrue(chk["changes_summary"]["requirements_changed"])

        # 本地存在未提交改动（含点文件首行）-> 默认拦截不覆盖且文件名不被截断
        (local / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
        (local / "app.py").write_text("VERSION = 999\n", encoding="utf-8")
        chk_dirty = updater.check_for_updates(local, fetch=False, branch="main")
        self.assertIn(".gitignore", chk_dirty["dirty_files"])
        self.assertIn("app.py", chk_dirty["dirty_files"])
        blocked = updater.apply_update(local, allow_dirty_stash=False, branch="main")
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked.get("dirty_blocked"))
        self.assertEqual((local / "app.py").read_text(encoding="utf-8"), "VERSION = 999\n")

        # 允许自动 stash 后快进成功
        applied = updater.apply_update(local, allow_dirty_stash=True, branch="main")
        self.assertTrue(applied["ok"], applied)
        self.assertTrue(applied["updated"])
        self.assertTrue(applied["stashed"])
        self.assertTrue(applied["requirements_changed"])
        self.assertTrue(applied["need_restart"])
        self.assertEqual((local / "app.py").read_text(encoding="utf-8"), "VERSION = 2\n")

        # 再次检查应为最新
        chk2 = updater.check_for_updates(local, fetch=True, branch="main")
        self.assertTrue(chk2["ok"])
        self.assertFalse(chk2["has_update"])

    def test_zip_mode_protects_user_data_and_blocks_path_traversal(self):
        install_dir = self.work / "zip_install"
        (install_dir / "apps").mkdir(parents=True)
        (install_dir / "data" / "m3").mkdir(parents=True)
        (install_dir / "batches" / "b1").mkdir(parents=True)
        (install_dir / "models").mkdir(parents=True)

        (install_dir / ".env").write_text("VLM_API_KEY=keep-secret\n", encoding="utf-8")
        (install_dir / "data" / "m3" / "keep.txt").write_text("my-dataset", encoding="utf-8")
        (install_dir / "batches" / "b1" / "keep.txt").write_text("my-batch", encoding="utf-8")
        (install_dir / "models" / "m1.pt").write_bytes(b"weights-bytes")
        (install_dir / "apps" / "hello.py").write_text("OLD = True\n", encoding="utf-8")
        (install_dir / "requirements.txt").write_text("pillow\n", encoding="utf-8")

        fake_commits = [
            {"sha": "abcdef1234567890", "commit": {"message": "feat: new ui\nbody", "committer": {"date": "2026-12-01T12:00:00Z"}}},
        ]
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("repo-main/apps/hello.py", "OLD = False\nNEW = True\n")
            zf.writestr("repo-main/requirements.txt", "pillow\nopencv-python\n")
            # 试图覆盖受保护目录与路径穿越，必须被跳过
            zf.writestr("repo-main/.env", "VLM_API_KEY=OVERWRITTEN\n")
            zf.writestr("repo-main/data/m3/keep.txt", "CORRUPTED")
            zf.writestr("repo-main/batches/b1/keep.txt", "CORRUPTED")
            zf.writestr("repo-main/models/m1.pt", b"CORRUPTED")
            zf.writestr("repo-main/../evil_escape.txt", "EVIL")
        zip_bytes = zip_buf.getvalue()

        chk = updater.check_for_updates(install_dir, api_transport=lambda url: fake_commits)
        self.assertTrue(chk["ok"])
        self.assertEqual(chk["mode"], "zip")
        self.assertTrue(chk["has_update"])
        self.assertEqual(chk["remote_short"], "abcdef1")

        res = updater.apply_update(
            install_dir,
            api_transport=lambda url: fake_commits,
            download_transport=lambda url: zip_bytes,
        )
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["updated"])
        self.assertTrue(res["requirements_changed"])
        self.assertEqual((install_dir / "apps" / "hello.py").read_text(encoding="utf-8"), "OLD = False\nNEW = True\n")
        # 严格校验个人配置与数据丝毫未动，且未发生路径穿越
        self.assertEqual((install_dir / ".env").read_text(encoding="utf-8"), "VLM_API_KEY=keep-secret\n")
        self.assertEqual((install_dir / "data" / "m3" / "keep.txt").read_text(encoding="utf-8"), "my-dataset")
        self.assertEqual((install_dir / "batches" / "b1" / "keep.txt").read_text(encoding="utf-8"), "my-batch")
        self.assertEqual((install_dir / "models" / "m1.pt").read_bytes(), b"weights-bytes")
        self.assertFalse((self.work / "evil_escape.txt").exists())

        # 更新后再查已是最新
        chk2 = updater.check_for_updates(install_dir, api_transport=lambda url: fake_commits)
        self.assertTrue(chk2["ok"])
        self.assertFalse(chk2["has_update"])


class TestHttpRoutesForWordAndUpdater(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name)
        self.batches = self.work / "batches"
        self.batches.mkdir()
        self.state = wb_server.WorkbenchState(root=desktop_shell.ROOT, batches_root=self.batches, port=0)
        handler = wb_server.make_handler(self.state)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.state.port = self.port
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.state.shutdown_all()
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_schema_inspect_path_accepts_doc_and_docx(self):
        docx_p = self.work / "std.docx"
        _build_sample_docx(docx_p, include_image=False, include_tiny_icon=False)
        code, data = self._req("POST", "/api/schema/inspect-path", {"path": str(docx_p)})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["ext"], ".docx")

        doc_p = self.work / "std.doc"
        doc_p.write_bytes(b"test")
        code2, data2 = self._req("POST", "/api/schema/inspect-path", {"path": str(doc_p)})
        self.assertEqual(code2, 200)
        self.assertEqual(data2["ext"], ".doc")

    def test_update_check_and_apply_http_routes(self):
        fake_check = {
            "ok": True,
            "mode": "git",
            "repo": "KJNSAIUDHWI/my_first_project",
            "branch": "main",
            "local_short": "ba8bdad",
            "remote_short": "ba8bdad",
            "has_update": False,
            "behind_count": 0,
            "ahead_count": 0,
            "commits": [],
            "message": "当前已是最新版本（ba8bdad）",
        }
        with mock.patch.object(updater, "check_for_updates", return_value=fake_check):
            code, res = self._req("GET", "/api/update/check?fetch=0")
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertFalse(res["has_update"])

        fake_apply = {**fake_check, "updated": False, "need_restart": False}
        with mock.patch.object(updater, "apply_update", return_value=fake_apply):
            code2, res2 = self._req("POST", "/api/update/apply", {"allow_dirty_stash": False})
        self.assertEqual(code2, 200)
        self.assertTrue(res2["ok"])


if __name__ == "__main__":
    unittest.main()
