# -*- coding: utf-8 -*-
"""Tests for M4 dataset/log support, VLM API pseudo-labeling, and Workbench prelabel API/CLI."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.workbench import cli as wb_cli, server as wb_serve, train_bridge  # noqa: E402
from training import box_log, vlm_prelabel, yolo_snapshot  # noqa: E402


class TestVlmPrelabelAndM4(unittest.TestCase):
    def _patch_box_log_root(self, data_dir: Path):
        return (
            mock.patch.object(box_log, "m_dir", side_effect=lambda m: data_dir / m),
            mock.patch.object(box_log, "m_progress", side_effect=lambda m: data_dir / m / "progress.csv"),
        )

    def test_box_log_m4_classes_and_pred_source_gate(self):
        self.assertEqual(box_log.CLASS_NAMES["m4"], {7: "小题号", 9: "填空行"})
        self.assertEqual(yolo_snapshot.MAPS["m4"], {7: 0, 9: 1})
        self.assertEqual(yolo_snapshot.NAMES["m4"], ["sub_no", "blank"])
        self.assertIn("m4", train_bridge.YOLO_TASKS)
        self.assertIn("m4", train_bridge.ALL_TASKS)

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            (data_dir / "m4" / "images").mkdir(parents=True)
            p1, p2 = self._patch_box_log_root(data_dir)
            with p1, p2:
                ev = box_log.append_event("m4", "q1", {
                    "e": "pred",
                    "model": "vlm_api:doubao",
                    "source": "vlm_api",
                    "cost_cny": 0.0018,
                    "prompt_tokens": 1200,
                    "completion_tokens": 90,
                    "boxes": [[7, 0.1, 0.2, 0.06, 0.08], [9, 0.5, 0.2, 0.6, 0.12]],
                })
                self.assertEqual(ev["来源"], "vlm_api")
                st = box_log.load_state("m4", "q1")
                self.assertFalse(st["reviewed"])
                self.assertEqual(st["pred_source"], "vlm_api")
                box_log.sync_progress("m4", "q1")
                prog = box_log.read_progress("m4")
                self.assertEqual(prog["q1"]["pred_source"], "vlm_api")
                self.assertEqual(prog["q1"]["status"], "已标")

                # Explicit human review turns reviewed=True
                box_log.append_event("m4", "q1", {"e": "review", "boxes": st["boxes"], "reviewer": "人工"})
                st2 = box_log.load_state("m4", "q1")
                self.assertTrue(st2["reviewed"])
                self.assertEqual(st2["pred_source"], "vlm_api")

    def test_prepare_m4_crops_and_prelabel_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            (data_dir / "m3" / "images").mkdir(parents=True)
            (data_dir / "m3" / "log").mkdir(parents=True)

            Image.new("RGB", (1000, 600), (255, 255, 255)).save(data_dir / "m3" / "images" / "2026.1.0001.物理.填空题区.jpg")
            Image.new("RGB", (1000, 600), (255, 255, 255)).save(data_dir / "m3" / "images" / "2026.1.0002.物理.填空题区.jpg")
            Image.new("RGB", (1000, 600), (255, 255, 255)).save(data_dir / "m3" / "images" / "2026.1.0003.物理.填空题区.jpg")

            p1, p2 = self._patch_box_log_root(data_dir)
            with p1, p2:
                # Reviewed valid M3 with 2 blocks
                box_log.append_event("m3", "2026.1.0001.物理.填空题区", {
                    "e": "review",
                    "boxes": [[5, 0.5, 0.25, 0.8, 0.3], [5, 0.5, 0.75, 0.8, 0.3]],
                })
                # Unreviewed M3 should be skipped when only_reviewed=True
                box_log.append_event("m3", "2026.1.0002.物理.填空题区", {
                    "e": "pred", "model": "m3", "boxes": [[5, 0.5, 0.5, 0.8, 0.5]],
                })
                # Special M3 must always be skipped
                box_log.append_event("m3", "2026.1.0003.物理.填空题区", {
                    "e": "special", "note": "糊了", "boxes": [[5, 0.5, 0.5, 0.8, 0.5]],
                })

            prep = vlm_prelabel.prepare_m4_crops_from_m3(root=root, only_reviewed=True)
            self.assertTrue(prep["ok"])
            self.assertEqual(prep["created"], 2)
            self.assertEqual(prep["total_m4_images"], 2)

            # Add 2 extra M4 images: one reviewed (must NEVER be overwritten), one special
            m4_img_dir = data_dir / "m4" / "images"
            Image.new("RGB", (800, 200), (255, 255, 255)).save(m4_img_dir / "2026.1.0004.物理.填空题区.单题1.jpg")
            Image.new("RGB", (800, 200), (255, 255, 255)).save(m4_img_dir / "2026.1.0005.物理.填空题区.单题1.jpg")
            with p1, p2:
                box_log.append_event("m4", "2026.1.0004.物理.填空题区.单题1", {
                    "e": "review", "boxes": [[7, 0.1, 0.2, 0.05, 0.1]],
                })
                box_log.append_event("m4", "2026.1.0005.物理.填空题区.单题1", {
                    "e": "special", "note": "坏图",
                })

            calls = []

            def fake_tx(cfg, prompt, user_text, img_bytes):
                calls.append(len(img_bytes))
                return {
                    "ms": 12.0,
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 50},
                    "content": json.dumps({
                        "sub_no": [[20, 20, 90, 90]],
                        "blank": [[100, 20, 420, 110], [480, 20, 820, 110]],
                    }),
                }

            with mock.patch.object(
                vlm_prelabel, "lookup_model_price",
                return_value={"input_per_m": 0.8, "output_per_m": 2.7, "cache_hit_per_m": 0.16},
            ):
                res = vlm_prelabel.run_prelabel("m4", root=root, engine="vlm_api", concurrency=2, transport=fake_tx)

            self.assertTrue(res["ok"])
            self.assertEqual(res["total"], 2)
            self.assertEqual(res["succeeded"], 2)
            self.assertEqual(res["skipped_reviewed"], 2)
            self.assertEqual(res["total_boxes"], 6)
            self.assertGreater(res["cost_cny"], 0.0)
            self.assertEqual(len(calls), 2)

            # Reviewed item was NOT touched
            rev_st = box_log.project(box_log._read_lines(data_dir / "m4" / "log" / "2026.1.0004.物理.填空题区.单题1.log"), "m4")
            self.assertTrue(rev_st["reviewed"])
            self.assertEqual(len(rev_st["boxes"]), 1)

            # Count reviewed vs api_pending via train_bridge
            cnts = train_bridge._count_reviewed_yolo(root, "m4")
            self.assertEqual(cnts["total_images"], 4)
            self.assertEqual(cnts["reviewed"], 1)
            self.assertEqual(cnts["special"], 1)
            self.assertEqual(cnts["api_pending"], 2)

            # Re-run without overwrite -> 0 processed (idempotent resume!)
            res2 = vlm_prelabel.run_prelabel("m4", root=root, engine="vlm_api", transport=fake_tx)
            self.assertEqual(res2["total"], 0)
            self.assertEqual(res2["skipped_existing_pred"], 2)

            # Reject VLM API on M1/M2
            with self.assertRaises(ValueError):
                vlm_prelabel.run_prelabel("m1", root=root, engine="vlm_api", transport=fake_tx)

    def test_m3_block_only_parse_and_m4_snapshot_excludes_unreviewed_api(self):
        boxes_m3 = vlm_prelabel.parse_vlm_prelabel_boxes(
            "m3",
            '```json\n{"blocks":[{"q":"13","box":[50,100,900,450],"num_box":[50,100,100,150]}]}\n```',
            1000, 1000, m3_mode="block_only",
        )
        self.assertEqual(len(boxes_m3), 1)
        self.assertEqual(boxes_m3[0][0], 5)

        boxes_m3_both = vlm_prelabel.parse_vlm_prelabel_boxes(
            "m3",
            '{"blocks":[{"q":"13","box":[50,100,900,450],"num_box":[50,100,100,150]}]}',
            1000, 1000, m3_mode="block_and_num",
        )
        self.assertEqual([b[0] for b in boxes_m3_both], [5, 6])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            train_dir = root / "train"
            (data_dir / "m4" / "images").mkdir(parents=True)
            (data_dir / "m4" / "log").mkdir(parents=True)
            run_dir = train_dir / "m4_test_run"
            run_dir.mkdir(parents=True)

            for idx in range(1, 4):
                Image.new("RGB", (600, 180), (255, 255, 255)).save(
                    data_dir / "m4" / "images" / f"2026.1.000{idx}.物理.填空题区1.单题1.jpg"
                )

            p1, p2 = self._patch_box_log_root(data_dir)
            with p1, p2:
                # 1 & 2 reviewed, 3 unreviewed API pseudo-label (must NOT enter snapshot)
                box_log.append_event("m4", "2026.1.0001.物理.填空题区1.单题1", {
                    "e": "review", "boxes": [[7, 0.1, 0.5, 0.05, 0.2], [9, 0.4, 0.5, 0.4, 0.3]],
                })
                box_log.append_event("m4", "2026.1.0002.物理.填空题区1.单题1", {
                    "e": "review", "boxes": [[9, 0.5, 0.5, 0.5, 0.3]],
                })
                box_log.append_event("m4", "2026.1.0003.物理.填空题区1.单题1", {
                    "e": "pred", "source": "vlm_api", "model": "vlm_api:doubao",
                    "boxes": [[9, 0.5, 0.5, 0.5, 0.3]],
                })

            with mock.patch.object(train_bridge, "DATA", data_dir), \
                 mock.patch.object(train_bridge, "ROOT", root), \
                 mock.patch("training.yolo_snapshot.ROOT", root), \
                 mock.patch("training.yolo_snapshot.TRAIN", train_dir), \
                 p1, p2:
                audit = train_bridge.create_yolo_workbench_snapshot("m4", run_dir)

            self.assertEqual(audit["counts"]["train"] + audit["counts"]["val"], 2)
            sel = (run_dir / "dataset_snapshot" / "selection.csv").read_text(encoding="utf-8")
            self.assertIn("0001", sel)
            self.assertIn("0002", sel)
            self.assertNotIn("0003", sel)

    def test_workbench_state_and_cli_prelabel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            batches = root / "batches"
            data_dir = root / "data"
            (data_dir / "m3" / "images").mkdir(parents=True)
            (data_dir / "m3" / "log").mkdir(parents=True)
            Image.new("RGB", (800, 400), (255, 255, 255)).save(data_dir / "m3" / "images" / "p1.填空题区.jpg")
            p1, p2 = self._patch_box_log_root(data_dir)
            with p1, p2:
                box_log.append_event("m3", "p1.填空题区", {"e": "review", "boxes": [[5, 0.5, 0.5, 0.6, 0.6]]})

            st = wb_serve.WorkbenchState(root=root, batches_root=batches, port=8899)
            prep = st.prepare_m4_crops({})
            self.assertTrue(prep["ok"])
            self.assertEqual(prep["created"], 1)
            snap = st.prelabel_job_snapshot()
            self.assertFalse(snap["running"])
            self.assertIn("cost_cny", snap)

            # Verify CLI prelabel parser & guard cleanly
            with mock.patch.object(sys, "argv", ["workbench", "prelabel", "--task", "m4", "--prepare-m4", "--limit", "5", "--json"]), \
                 mock.patch.object(wb_cli, "cmd_prelabel", return_value=0) as m_cmd:
                rc = wb_cli.main()
            self.assertEqual(rc, 0)
            self.assertEqual(m_cmd.call_args[0][0].task, "m4")


if __name__ == "__main__":
    unittest.main()
