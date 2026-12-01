# -*- coding: utf-8 -*-
"""Tests for 8904 Method-1 child prelabeling (M1->M3, M3->M4), amber pseudo-box verify gate, and CLI."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.review import server as review_srv  # noqa: E402
from apps.workbench import cli as wb_cli  # noqa: E402
from training import box_log  # noqa: E402


class TestReviewPrelabelChild(unittest.TestCase):
    def _setup_review_dir(self, root: Path) -> Path:
        rec_dir = root / "recognized"
        (rec_dir / "pages").mkdir(parents=True)
        (rec_dir / "images").mkdir(parents=True)
        Image.new("RGB", (1000, 1400), (255, 255, 255)).save(rec_dir / "images" / "p001.jpg", format="JPEG")
        boxes = [
            {"cls": 4, "box": [100, 200, 900, 600], "source": "yolo", "verified": False},
            {"cls": 4, "box": [100, 700, 900, 1200], "source": "yolo", "verified": False},
            # Old M3 inside zone 1 (must stay untouched when prelabeling zone 2!)
            {"cls": 5, "box": [120, 240, 860, 560], "source": "yolo", "verified": False, "tag": "z1_keep"},
            # Old bad M3 inside zone 2 (must be replaced when prelabeling zone 2!)
            {"cls": 5, "box": [120, 740, 500, 900], "source": "yolo", "verified": False, "tag": "z2_old"},
        ]
        page = {
            "id": "p001", "name": "20261201_phys_0001", "image": "images/p001.jpg",
            "width": 1000, "height": 1400, "boxes": boxes, "items": [],
        }
        (rec_dir / "manifest.json").write_text(json.dumps({"batch": "test_m1_m3_m4"}), encoding="utf-8")
        (rec_dir / "pages" / "p001.json").write_text(json.dumps(page, ensure_ascii=False), encoding="utf-8")
        (rec_dir / "results.json").write_text(json.dumps({"status": "本地检测完成", "pages": [page]}, ensure_ascii=False), encoding="utf-8")
        return rec_dir

    def test_m1_to_m3_and_m3_to_m4_and_confirm_sync_promotion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec_dir = self._setup_review_dir(root)
            store = review_srv.ReviewStore(rec_dir)

            def fake_tx(cfg, sp, up, raw):
                if "sub_no" in sp:
                    return {
                        "ms": 15.0,
                        "usage": {"prompt_tokens": 600, "completion_tokens": 50},
                        "content": json.dumps({"sub_no": [[20, 80, 90, 220]], "blank": [[130, 80, 620, 230]]}),
                    }
                return {
                    "ms": 20.0,
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 90},
                    "content": json.dumps({
                        "blocks": [
                            {"q": "21", "box": [30, 50, 950, 440], "num_box": [30, 50, 110, 140]},
                            {"q": "22", "box": [30, 500, 950, 940], "num_box": [30, 500, 110, 590]},
                        ]
                    }),
                }

            # 1) M1 (cls=4, zone 2) -> M3 VLM API
            r_m3 = store.prelabel_child_boxes({
                "page_id": "p001", "parent_cls": 4, "parent_box": [100, 700, 900, 1200], "target": "auto",
            }, transport=fake_tx)
            self.assertTrue(r_m3["ok"])
            self.assertEqual(r_m3["target"], "m3")
            self.assertEqual(r_m3["removed_count"], 1)
            self.assertEqual(len(r_m3["added_boxes"]), 4)  # 2x cls5 + 2x cls6
            # Zone 1 M3 untouched; zone 2 old M3 replaced by unverified vlm_api boxes
            self.assertTrue(any(b.get("tag") == "z1_keep" for b in r_m3["boxes"]))
            self.assertFalse(any(b.get("tag") == "z2_old" for b in r_m3["boxes"]))
            vlm_m3 = [b for b in r_m3["boxes"] if b["cls"] == 5 and b.get("source") == "vlm_api"]
            self.assertEqual(len(vlm_m3), 2)
            self.assertTrue(all(b.get("verified") is False for b in vlm_m3))

            # 2) M3 (cls=5) -> M4 VLM API
            r_m4 = store.prelabel_child_boxes({
                "page_id": "p001", "parent_cls": 5, "parent_box": vlm_m3[0]["box"], "target": "auto",
            }, transport=fake_tx)
            self.assertTrue(r_m4["ok"])
            self.assertEqual(r_m4["target"], "m4")
            self.assertEqual(sorted(b["cls"] for b in r_m4["added_boxes"]), [7, 9])
            self.assertTrue(all(b.get("source") == "vlm_api" and b.get("verified") is False for b in r_m4["added_boxes"]))

            # 3) Human submit_page promotes kept pseudo-boxes to verified=True & syncs M1..M4!
            fake_data = root / "data"
            with mock.patch.object(box_log, "m_dir", side_effect=lambda m: fake_data / m), \
                 mock.patch.object(box_log, "m_progress", side_effect=lambda m: fake_data / m / "progress.csv"), \
                 mock.patch.object(review_srv, "ROOT_DIR", root):
                sub = store.submit_page({
                    "page_id": "p001",
                    "reviewer": "老师A",
                    "page_status": "已确认",
                    "boxes": r_m4["boxes"],
                    "boxes_modified": True,
                    "sync_log": True,
                }, allow_sync_data=True)
            self.assertTrue(sub["ok"])
            self.assertTrue(all(b.get("verified") is True for b in sub["boxes"]))
            self.assertTrue(sub["sync"]["synced"])
            self.assertEqual(sub["sync"]["m3_crops"], 2)
            self.assertGreaterEqual(sub["sync"]["m4_synced"], 1)
            self.assertTrue((fake_data / "m4" / "log" / "20261201_phys_0001.填空题区.2.单题1.log").is_file())
            # Also verify pages/p001.json got verified=True persisted
            pf_after = json.loads((rec_dir / "pages" / "p001.json").read_text(encoding="utf-8"))
            self.assertTrue(all(b.get("verified") is True for b in pf_after["boxes"]))

    def test_review_http_endpoint_and_cli_prelabel_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec_dir = self._setup_review_dir(root)
            srv = review_srv.make_server(rec_dir, port=0, allow_sync_data=False)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                fake_resp = {
                    "ok": True,
                    "task": "m3",
                    "yolo_boxes": [[5, 0.5, 0.5, 0.8, 0.8]],
                    "pixel_boxes": [{"cls": 5, "box": [140.0, 740.0, 860.0, 1140.0], "conf": 0.92, "source": "vlm_api", "verified": False, "model": "vlm_api:mock"}],
                    "usage": {"prompt_tokens": 700, "completion_tokens": 50},
                    "cost_cny": 0.0007,
                    "ms": 10.0,
                    "model": "vlm_api:mock",
                    "raw_content": "{}",
                }
                with mock.patch("training.vlm_box_infer.infer_m3_vlm_on_image", return_value=fake_resp):
                    with mock.patch.object(
                        sys, "argv",
                        ["workbench", "review", "prelabel-child", "--page", "p001", "--box-index", "1", "--review-url", base, "--json", "--quiet"],
                    ):
                        rc = wb_cli.main()
                self.assertEqual(rc, 0)
                after = json.loads((rec_dir / "results.json").read_text(encoding="utf-8"))
                self.assertTrue(any(b.get("source") == "vlm_api" and b["cls"] == 5 for b in after["pages"][0]["boxes"]))
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
