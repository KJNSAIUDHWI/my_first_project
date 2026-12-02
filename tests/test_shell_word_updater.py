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

        (install_dir / "config.json").write_text(
            json.dumps({"schema_version": 2, "vlm": {"active": "doubao", "profiles": {"doubao": {"api_key": "keep-config-secret"}}}}, ensure_ascii=False),
            encoding="utf-8",
        )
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
            zf.writestr("repo-main/config.json", '{"vlm":{"profiles":{"doubao":{"api_key":"OVERWRITTEN"}}}}')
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
        # 严格校验个人配置（含 config.json 明文 API Key）与数据丝毫未动，且未发生路径穿越
        saved_cfg = json.loads((install_dir / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_cfg["vlm"]["profiles"]["doubao"]["api_key"], "keep-config-secret")
        self.assertEqual(saved_cfg["version"]["sha"], "abcdef1234567890")
        self.assertEqual((install_dir / ".env").read_text(encoding="utf-8"), "VLM_API_KEY=keep-secret\n")
        self.assertEqual((install_dir / "data" / "m3" / "keep.txt").read_text(encoding="utf-8"), "my-dataset")
        self.assertEqual((install_dir / "batches" / "b1" / "keep.txt").read_text(encoding="utf-8"), "my-batch")
        self.assertEqual((install_dir / "models" / "m1.pt").read_bytes(), b"weights-bytes")
        self.assertFalse((self.work / "evil_escape.txt").exists())

        # 更新后再查已是最新
        chk2 = updater.check_for_updates(install_dir, api_transport=lambda url: fake_commits)
        self.assertTrue(chk2["ok"])
        self.assertFalse(chk2["has_update"])

    def test_fast_info_refs_git_skips_fetch_when_latest_or_ahead(self):
        if not shutil.which("git"):
            self.skipTest("git not installed")
        repo = self.work / "fast_git_repo"
        repo.mkdir()
        self._git(repo, "init", "-b", "main")
        self._git(repo, "config", "user.email", "test@example.com")
        self._git(repo, "config", "user.name", "Tester")
        self._git(repo, "remote", "add", "origin", "https://github.com/demo/proj.git")
        (repo / "app.py").write_text("V = 1\n", encoding="utf-8")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-m", "init v1")
        sha1 = self._git(repo, "rev-parse", "HEAD")

        # 1) 启动静默初始化：首次写入 .app_version.json，二次跳过不重写
        m1 = updater.ensure_local_version_meta(repo)
        self.assertEqual(m1["sha"], sha1)
        self.assertEqual(m1["source"], "git_head")
        meta_file = repo / updater.VERSION_META_FILE
        self.assertTrue(meta_file.is_file())
        mtime1 = meta_file.stat().st_mtime_ns
        m2 = updater.ensure_local_version_meta(repo)
        self.assertEqual(m2["sha"], sha1)
        self.assertEqual(meta_file.stat().st_mtime_ns, mtime1)

        # 2) 构造真实 Git Smart-HTTP pkt-line 响应
        ref_line = f"{sha1} refs/heads/main\n".encode("ascii")
        pkt_payload = (
            b"001e# service=git-upload-pack\n0000"
            + f"{len(ref_line) + 4:04x}".encode("ascii")
            + ref_line
            + b"0000"
        )
        self.assertEqual(updater._parse_git_info_refs_sha(pkt_payload, "main"), sha1)

        # 断言：远端哈希一致时走 fast_check 且绝不调用 git fetch
        git_cmds: list[list[str]] = []
        orig_run_git = updater._run_git

        def spy_run_git(r, args, timeout=25.0):
            git_cmds.append(list(args))
            return orig_run_git(r, args, timeout=timeout)

        with mock.patch.object(updater, "_run_git", side_effect=spy_run_git):
            chk = updater.check_for_updates(repo, fetch=True, branch="main", ref_transport=lambda u: pkt_payload)
        self.assertTrue(chk["ok"], chk)
        self.assertFalse(chk["has_update"])
        self.assertTrue(chk.get("fast_check"))
        self.assertFalse(any(cmd and cmd[0] == "fetch" for cmd in git_cmds), git_cmds)

        # 3) 本地再提交一个新 commit（本地领先远端 1 个提交），同样无需 git fetch
        (repo / "app.py").write_text("V = 2\n", encoding="utf-8")
        self._git(repo, "commit", "-am", "local ahead")
        git_cmds.clear()
        with mock.patch.object(updater, "_run_git", side_effect=spy_run_git):
            chk_ahead = updater.check_for_updates(repo, fetch=True, branch="main", ref_transport=lambda u: pkt_payload)
        self.assertTrue(chk_ahead["ok"], chk_ahead)
        self.assertFalse(chk_ahead["has_update"])
        self.assertEqual(chk_ahead["ahead_count"], 1)
        self.assertTrue(chk_ahead.get("fast_check"))
        self.assertFalse(any(cmd and cmd[0] == "fetch" for cmd in git_cmds), git_cmds)

    def test_zip_export_subst_silent_init_and_403_resilience(self):
        sha_old = "1" * 40
        sha_new = "2" * 40
        install_dir = self.work / "zip_export_subst"
        (install_dir / "apps" / "workbench").mkdir(parents=True)
        (install_dir / "apps" / "workbench" / "_archive_meta.txt").write_text(
            f"sha={sha_old}\ndate=2026-12-01 10:00:00 +0800\nsubject=feat: baked zip\n",
            encoding="utf-8",
        )
        (install_dir / "apps" / "hello.py").write_text("X = 1\n", encoding="utf-8")

        # 1) 首次启动静默写入 .app_version.json（直接识别 GitHub ZIP export-subst 元数据）
        meta = updater.ensure_local_version_meta(install_dir)
        self.assertEqual(meta["sha"], sha_old)
        self.assertEqual(meta["source"], "archive_meta")
        self.assertEqual(meta["commit_subject"], "feat: baked zip")

        def make_pkt(sha: str) -> bytes:
            line = f"{sha} refs/heads/main\n".encode("ascii")
            return b"001e# service=git-upload-pack\n0000" + f"{len(line) + 4:04x}".encode("ascii") + line + b"0000"

        def api_403(_url: str):
            raise urllib.error.HTTPError(_url, 403, "rate limit exceeded", {}, None)

        # 2) 与远端一致 -> 秒判最新，不调 api.github.com
        chk_same = updater.check_for_updates(
            install_dir,
            ref_transport=lambda u: make_pkt(sha_old),
            api_transport=api_403,
        )
        self.assertTrue(chk_same["ok"], chk_same)
        self.assertFalse(chk_same["has_update"])
        self.assertTrue(chk_same.get("fast_check"))

        # 3) 远端更新 + api.github.com 403 限流 -> 仍正常发现更新并完成增量升级
        chk_new = updater.check_for_updates(
            install_dir,
            ref_transport=lambda u: make_pkt(sha_new),
            api_transport=api_403,
        )
        self.assertTrue(chk_new["ok"], chk_new)
        self.assertTrue(chk_new["has_update"])
        self.assertEqual(chk_new["remote_sha"], sha_new)

        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.comment = sha_new.encode("ascii")
            zf.writestr("proj-main/apps/hello.py", "X = 2\n")
            zf.writestr(
                "proj-main/apps/workbench/_archive_meta.txt",
                f"sha={sha_new}\ndate=2026-12-02 12:00:00 +0800\nsubject=feat: upgraded via zip\n",
            )
        applied = updater.apply_update(
            install_dir,
            ref_transport=lambda u: make_pkt(sha_new),
            api_transport=api_403,
            download_transport=lambda u: zbuf.getvalue(),
        )
        self.assertTrue(applied["ok"], applied)
        self.assertTrue(applied["updated"])
        self.assertEqual((install_dir / "apps" / "hello.py").read_text(encoding="utf-8"), "X = 2\n")
        saved = updater._read_version_meta(install_dir)
        self.assertEqual(saved["sha"], sha_new)
        self.assertEqual(saved["commit_subject"], "feat: upgraded via zip")

        # 4) 旧版无 _archive_meta.txt 的手动 ZIP -> 首次静默计算本地代码 SHA-256（规范化 CRLF/LF），二次不重复算
        legacy_dir = self.work / "legacy_zip"
        (legacy_dir / "apps").mkdir(parents=True)
        (legacy_dir / "apps" / "demo.py").write_bytes(b"a = 1\r\nb = 2\r\n")
        m_leg = updater.ensure_local_version_meta(legacy_dir)
        self.assertEqual(m_leg["source"], "local_sha256")
        self.assertEqual(len(m_leg["code_sha256"]), 64)
        # 验证 CRLF 与 LF 算出的本地代码哈希完全一致
        legacy_lf = self.work / "legacy_zip_lf"
        (legacy_lf / "apps").mkdir(parents=True)
        (legacy_lf / "apps" / "demo.py").write_bytes(b"a = 1\nb = 2\n")
        self.assertEqual(updater.compute_local_code_sha256(legacy_dir), updater.compute_local_code_sha256(legacy_lf))
        with mock.patch.object(updater, "compute_local_code_sha256", side_effect=AssertionError("should skip recompute")):
            m_leg2 = updater.ensure_local_version_meta(legacy_dir)
        self.assertEqual(m_leg2["code_sha256"], m_leg["code_sha256"])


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
