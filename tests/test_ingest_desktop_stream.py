# -*- coding: utf-8 -*-
"""零拷贝改卷入库、逐图学科映射、浏览器暂存、缩略图、流式答案解析与桌面壳路径提取单元测试。"""
from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path
from PIL import Image

from apps.workbench import core, desktop_shell
from engine import exam_schema


class TestIngestDesktopAndStream(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name)
        self.batches = self.work / "batches"
        self.batches.mkdir(parents=True, exist_ok=True)
        self.src_dir = self.work / "期中试卷"
        self.src_dir.mkdir(parents=True, exist_ok=True)
        self.img1 = self.src_dir / "IMG_001.jpg"
        self.img2 = self.src_dir / "IMG_002.png"
        self.img3 = self.src_dir / "IMG_003.jpg"
        Image.new("RGB", (240, 320), (240, 220, 200)).save(self.img1, "JPEG")
        Image.new("RGB", (240, 320), (200, 230, 240)).save(self.img2, "PNG")
        Image.new("RGB", (240, 320), (220, 240, 210)).save(self.img3, "JPEG")

    def tearDown(self):
        self._tmp.cleanup()

    def test_inspect_ingest_path_returns_full_file_list(self):
        info = core.inspect_ingest_path(self.src_dir, self.batches)
        self.assertTrue(info["ok"])
        self.assertEqual(info["kind"], "folder")
        self.assertEqual(info["image_count"], 3)
        self.assertEqual(len(info["files"]), 3)
        names = [x["name"] for x in info["files"]]
        self.assertEqual(names, ["IMG_001.jpg", "IMG_002.png", "IMG_003.jpg"])
        self.assertTrue(all(Path(x["path"]).is_file() for x in info["files"]))

    def test_zero_copy_grading_ingest_does_not_duplicate_originals(self):
        # 仅保留 2 张（模拟用户点 × 剔除第 3 张）
        meta = core.ingest_batch(
            source_dir=self.src_dir,
            subject="通用",
            batches_root=self.batches,
            selected_files=[str(self.img1), str(self.img3)],
            copy_images=False,
        )
        self.assertEqual(meta["storage_mode"], "reference")
        self.assertEqual(meta["total_images"], 2)
        bdir = Path(meta["batch_dir"])
        # 零拷贝模式不应创建 images/ 复制双份原图
        self.assertFalse((bdir / "images").exists())
        sm = Path(meta["source_manifest"])
        self.assertTrue(sm.is_file())
        listed = core.list_batch_image_paths(meta)
        self.assertEqual([p.resolve() for p in listed], [self.img1.resolve(), self.img3.resolve()])

    def test_iteration_ingest_applies_per_file_subject_premapping(self):
        fmap = {
            str(self.img1.resolve()): "物理",
            str(self.img2.resolve()): "化学",
            str(self.img3.resolve()): "化学",
        }
        meta = core.ingest_batch(
            source_dir=self.src_dir,
            subject="物理",
            batches_root=self.batches,
            batch_name="混科联考",
            selected_files=[str(self.img1), str(self.img2), str(self.img3)],
            file_subjects=fmap,
            copy_images=True,
        )
        self.assertEqual(meta["storage_mode"], "copy")
        self.assertEqual(meta["subject_counts"], {"物理": 1, "化学": 2})
        imgs = sorted(p.name for p in Path(meta["images_dir"]).iterdir())
        self.assertEqual(len(imgs), 3)
        self.assertTrue(any("_物理_0001.jpg" in n for n in imgs), imgs)
        self.assertTrue(any("_化学_0002.jpg" in n for n in imgs), imgs)
        self.assertTrue(any("_化学_0003.jpg" in n for n in imgs), imgs)

        with (Path(meta["batch_dir"]) / "manifest.csv").open("r", encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual([r["subject"] for r in rows], ["物理", "化学", "化学"])

    def test_stage_uploaded_file_does_not_pollute_batches(self):
        raw = self.img1.read_bytes()
        st = core.stage_uploaded_file("IMG_001.jpg", raw, batches_root=self.batches, session_id="s1", rel_path="高三/IMG_001.jpg")
        self.assertTrue(st["ok"])
        self.assertTrue(Path(st["path"]).is_file())
        self.assertEqual(core.list_batches(self.batches), [])

    def test_stream_parse_schema_via_vlm_emits_tps_and_normalizes(self):
        txt_file = self.work / "ans.txt"
        txt_file.write_text("1. A  2. BD  13(1) 2.5", encoding="utf-8")
        manifest = exam_schema.extract_answer_source(txt_file, self.work / "ans_out")

        json_str = json.dumps({
            "title": "高三物理期中",
            "subject": "物理",
            "choices": {
                "1": {"answer": "A", "type": "single", "score": 4},
                "2": {"answer": "BD", "type": "multi", "score": 6, "partial_score": 3},
            },
            "fills": {
                "13": {
                    "score_per_blank": 2,
                    "sub_questions": {"1": {"blanks": 1, "answers": ["2.5"], "scores": [2]}},
                }
            },
        }, ensure_ascii=False)

        def mock_stream(payload):
            self.assertTrue(payload.get("stream"))
            step = 24
            for i in range(0, len(json_str), step):
                yield {"choices": [{"delta": {"content": json_str[i:i + step]}}]}
            yield {"choices": [], "usage": {"completion_tokens": 96}}

        events = []
        res = exam_schema.stream_parse_schema_via_vlm(
            manifest,
            subject="物理",
            on_event=events.append,
            stream_transport=mock_stream,
        )
        self.assertEqual(res["tokens"], 96)
        self.assertGreater(res["tok_per_sec"], 0)
        self.assertIn("1", res["schema"]["choices"])
        self.assertEqual(res["schema"]["choices"]["2"]["answer"], "BD")
        self.assertTrue(any(e.get("event") == "delta" and e.get("tok_per_sec", 0) > 0 for e in events))

    def test_desktop_shell_extract_drop_paths(self):
        ev = {
            "dataTransfer": {
                "files": [
                    {"name": "期中", "pywebviewFullPath": r"D:\试卷\期中"},
                    {"name": "期中", "pywebviewFullPath": r"D:\试卷\期中"},
                    {"name": "单图.jpg", "pywebviewFullPath": r"D:\试卷\单图.jpg"},
                ]
            }
        }
        paths = desktop_shell._extract_drop_paths(ev)
        self.assertEqual(paths, [r"D:\试卷\期中", r"D:\试卷\单图.jpg"])

    def test_desktop_bridge_open_url_validates_and_opens_http(self):
        from unittest import mock
        from apps.workbench import desktop_shell

        bridge = desktop_shell.DesktopBridge(desktop_shell.ROOT)
        bad = bridge.open_url("about:blank")
        self.assertFalse(bad["ok"])
        bad_js = bridge.open_url("javascript:alert(1)")
        self.assertFalse(bad_js["ok"])

        opened = []
        with mock.patch.object(desktop_shell.webbrowser, "open", side_effect=lambda u, new=2: opened.append(u) or True):
            ok = bridge.open_url("http://127.0.0.1:8904/?reviewer=%E4%B8%BB%E6%9C%BA")
        self.assertTrue(ok["ok"])
        self.assertEqual(opened, ["http://127.0.0.1:8904/?reviewer=%E4%B8%BB%E6%9C%BA"])

    def test_single_instance_mutex_and_native_launcher_contract(self):
        import os
        from apps.workbench import desktop_shell

        if os.name == "nt":
            name = f"Local\\AutoGradeTestMutex_{os.getpid()}"
            h1 = desktop_shell._acquire_single_instance_mutex(name)
            self.assertIsNotNone(h1)
            try:
                h2 = desktop_shell._acquire_single_instance_mutex(name)
                self.assertIsNone(h2)
            finally:
                desktop_shell._release_single_instance_mutex(h1)
            h3 = desktop_shell._acquire_single_instance_mutex(name)
            self.assertIsNotNone(h3)
            desktop_shell._release_single_instance_mutex(h3)

        cs_src = (desktop_shell.ROOT / "apps" / "workbench" / "launcher.cs").read_text(encoding="utf-8")
        self.assertIn("AutoGradeWorkbench_Desktop_8888", cs_src)
        self.assertIn("class NativeWebViewHost", cs_src)
        self.assertIn("postMessageWithAdditionalObjects", cs_src)
        self.assertIn("this.BeginInvoke", cs_src)
        exe_path = desktop_shell.ROOT / "自动改卷工作台.exe"
        self.assertTrue(exe_path.is_file() and exe_path.stat().st_size > 10000)


if __name__ == "__main__":
    unittest.main()
