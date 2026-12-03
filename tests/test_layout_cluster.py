# -*- coding: utf-8 -*-
"""Tests for engine/layout_cluster.py & training/crop_sync.py & training/vlm_box_infer.py."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine import layout_cluster  # noqa: E402
from training import box_log, crop_sync, vlm_box_infer  # noqa: E402


def _make_exam_img(path: Path, layout_type: str) -> None:
    im = Image.new("RGB", (1000, 1400), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    if layout_type == "A":
        # Layout A: top choice zone + 2 stacked fill zones
        draw.rectangle([100, 100, 900, 380], outline=(30, 30, 30), width=4)
        for y in range(440, 820, 40):
            draw.line([(120, y), (880, y)], fill=(40, 40, 40), width=2)
        draw.rectangle([100, 880, 900, 1300], outline=(30, 30, 30), width=4)
        draw.ellipse([580, 960, 820, 1200], outline=(20, 20, 20), width=4)
    elif layout_type == "B":
        # Layout B: pure 1 big fill zone
        for y in range(160, 1260, 55):
            draw.line([(80, y), (920, y)], fill=(50, 50, 50), width=3)
    im.save(path, format="JPEG", quality=90)


class TestLayoutClusterAndPrimitives(unittest.TestCase):
    def test_two_layouts_outliers_medoid_and_hungarian_swap(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec_dir = Path(tmp) / "recognized"
            (rec_dir / "pages").mkdir(parents=True)
            pages = []

            # 4 pages of Layout A (1 choice + 2 fill zones: z1 top, z2 bottom)
            for idx in range(1, 5):
                pid = f"pA{idx}"
                img = rec_dir / "pages" / f"{pid}.jpg"
                _make_exam_img(img, "A")
                jitter = (idx - 2) * 8
                # Deliberately swap fill box order on pA3 to verify Hungarian slot alignment
                fill_top = {"cls": 4, "box": [100 + jitter, 420, 900, 830]}
                fill_bot = {"cls": 4, "box": [100, 870 + jitter, 900, 1310]}
                fills = [fill_bot, fill_top] if idx == 3 else [fill_top, fill_bot]
                boxes = [
                    {"cls": 0, "box": [20, 40, 90, 360]},
                    {"cls": 1, "box": [100, 100, 900, 380]},
                    *fills,
                    # 2 M3 boxes inside z1, 1 M3 box inside z2
                    {"cls": 5, "box": [120, 450, 860, 610]},
                    {"cls": 5, "box": [120, 640, 860, 800]},
                    {"cls": 5, "box": [120, 900, 860, 1260]},
                ]
                pages.append({
                    "id": pid, "name": pid, "image": f"pages/{pid}.jpg",
                    "width": 1000, "height": 1400, "boxes": boxes, "items": [],
                })

            # 3 pages of Layout B (0 choice + 1 large fill zone)
            for idx in range(1, 4):
                pid = f"pB{idx}"
                img = rec_dir / "pages" / f"{pid}.jpg"
                _make_exam_img(img, "B")
                pages.append({
                    "id": pid, "name": pid, "image": f"pages/{pid}.jpg",
                    "width": 1000, "height": 1400,
                    "boxes": [
                        {"cls": 4, "box": [80, 140, 920, 1280]},
                        {"cls": 5, "box": [100, 200, 900, 700]},
                    ],
                    "items": [],
                })

            # 1 empty back page + 1 error page
            empty_img = rec_dir / "pages" / "pEmpty.jpg"
            _make_exam_img(empty_img, "empty")
            pages.append({
                "id": "pEmpty", "name": "pEmpty", "image": "pages/pEmpty.jpg",
                "width": 1000, "height": 1400, "boxes": [{"cls": 0, "box": [10, 10, 60, 200]}], "items": [],
            })
            pages.append({
                "id": "pErr", "name": "pErr", "image": "pages/missing.jpg",
                "width": 0, "height": 0, "error": "读图失败", "boxes": [], "items": [],
            })

            (rec_dir / "results.json").write_text(json.dumps({"pages": pages}, ensure_ascii=False), encoding="utf-8")

            plan = layout_cluster.build_initial_routing_plan("batch_test", rec_dir, root=Path(tmp))
            self.assertEqual(plan["total_pages"], 9)
            self.assertEqual(plan["valid_pages"], 7)
            self.assertEqual(len(plan["clusters"]), 2)
            self.assertFalse(plan["switches"]["api_prelabel_enabled"])
            self.assertFalse(plan["switches"]["ocr_handwriting_enabled"])

            c_a = plan["clusters"][0]
            c_b = plan["clusters"][1]
            self.assertEqual(c_a["count"], 4)
            self.assertEqual(c_b["count"], 3)
            self.assertEqual(len(c_a["slots"]), 2)
            self.assertEqual(c_a["slots"][0]["slot_id"], "z1")
            self.assertEqual(c_a["slots"][1]["slot_id"], "z2")
            self.assertEqual(c_a["slots"][0]["m3_engine"], "yolo")
            self.assertEqual(c_a["slots"][0]["m4_engine"], "skip")
            self.assertAlmostEqual(c_a["slots"][0]["m3_yolo_count_avg"], 2.0, places=2)
            self.assertAlmostEqual(c_a["slots"][1]["m3_yolo_count_avg"], 1.0, places=2)

            # Outliers isolated cleanly
            out_ids = {o["outlier_id"]: o["page_ids"] for o in plan["outliers"]}
            self.assertEqual(out_ids["outlier:empty"], ["pEmpty"])
            self.assertEqual(out_ids["outlier:error"], ["pErr"])

            # Verify Hungarian matching aligns swapped z1/z2 on pA3 back to right slots
            p3 = next(p for p in pages if p["id"] == "pA3")
            p3_fills = [b for b in p3["boxes"] if b["cls"] == 4]
            matched = layout_cluster.match_page_slots(p3_fills, 1000, 1400, c_a["slots"])
            self.assertLess(matched["z1"]["box"][1], matched["z2"]["box"][1])

            # Cost estimate is 0 when all yolo; selecting z2 -> vlm_api computes exact calls
            self.assertEqual(plan["estimate"]["m3_api_calls"], 0)
            self.assertEqual(plan["estimate"]["est_cost_cny"], 0.0)
            c_a["slots"][1]["m3_engine"] = "vlm_api"
            c_a["slots"][1]["m4_engine"] = "vlm_api"
            est = layout_cluster.estimate_routing_cost(plan, root=Path(tmp))
            self.assertEqual(est["m3_api_calls"], 4)
            self.assertEqual(est["m4_api_calls_est"], 4)
            self.assertGreater(est["est_cost_cny"], 0.0)

    def test_vlm_box_infer_primitives_and_thin_blank_guard(self):
        # 1) Thin single-row M3 crop upward padding
        x1, y1, x2, y2 = vlm_box_infer.pad_thin_crop_bounds([100, 200, 800, 222], 1000, 1000, min_h=38)
        self.assertGreaterEqual(y2 - y1, 38)
        self.assertLess(y1, 200)

        # 2) M3 num_box prompt explicitly forbids including sub-question numbers
        self.assertIn("严禁", vlm_box_infer.M3_BLOCK_NUM_PROMPT)
        self.assertIn("(1)", vlm_box_infer.M3_BLOCK_NUM_PROMPT)

        # 3) M4 blank box floor prevents ultra-flat lines on tall crops
        m4_boxes = vlm_box_infer.parse_vlm_prelabel_boxes(
            "m4",
            json.dumps({"sub_no": [[20, 400, 80, 480]], "blank": [[100, 500, 600, 515]]}),
            1000, 200,
        )
        blanks = [b for b in m4_boxes if b[0] == 9]
        self.assertEqual(len(blanks), 1)
        self.assertGreaterEqual(blanks[0][4] * 200, 19.5)

        # 4) Single-image primitives return pixel boxes with offset + source=vlm_api + verified=False
        im = Image.new("RGB", (600, 300), (255, 255, 255))

        def fake_m3(cfg, sp, up, raw):
            return {
                "ms": 15.0,
                "usage": {"prompt_tokens": 900, "completion_tokens": 80},
                "content": json.dumps({"blocks": [{"q": "14", "box": [50, 100, 950, 800], "num_box": [50, 100, 130, 220]}]}),
            }

        res = vlm_box_infer.infer_m3_vlm_on_image(
            im, m3_mode="block_and_num", offset_x=100, offset_y=400, transport=fake_m3,
        )
        self.assertTrue(res["ok"])
        self.assertEqual([b["cls"] for b in res["pixel_boxes"]], [5, 6])
        self.assertEqual([b["stage"] for b in res["pixel_boxes"]], ["m3", "m3"])
        self.assertEqual(res["pixel_boxes"][0]["source"], "vlm_api")
        self.assertFalse(res["pixel_boxes"][0]["verified"])
        self.assertAlmostEqual(res["pixel_boxes"][0]["box"][0], 130.0, places=0)
        self.assertAlmostEqual(res["pixel_boxes"][0]["box"][1], 430.0, places=0)

    def test_landscape_two_column_slot_order_left_before_right(self):
        """横版左右双栏试卷即使右栏起得比左栏高，槽位顺序仍须先左栏(z1)后右栏(z2)。"""
        with tempfile.TemporaryDirectory() as tmp:
            rec_dir = Path(tmp) / "recognized"
            (rec_dir / "pages").mkdir(parents=True)
            img = rec_dir / "pages" / "p000.jpg"
            Image.new("RGB", (1600, 1100), (255, 255, 255)).save(img, format="JPEG")
            # Left fill zone starts lower (y=580), right fill zone starts higher (y=360)
            page = {
                "id": "p000", "name": "phys_2col", "image": "pages/p000.jpg",
                "width": 1600, "height": 1100,
                "boxes": [
                    {"cls": 4, "box": [790, 360, 1460, 960]},  # right column (higher y1!)
                    {"cls": 4, "box": [80, 580, 720, 960]},    # left column (lower y1!)
                ],
                "items": [],
            }
            (rec_dir / "results.json").write_text(json.dumps({"pages": [page]}, ensure_ascii=False), encoding="utf-8")
            plan = layout_cluster.build_initial_routing_plan("batch_2col", rec_dir, root=Path(tmp))
            slots = plan["clusters"][0]["slots"]
            self.assertEqual(len(slots), 2)
            # z1 MUST be left column (x center < 0.5), z2 MUST be right column (x center > 0.5)
            self.assertLess((slots[0]["norm_box"][0] + slots[0]["norm_box"][2]) * 0.5, 0.5)
            self.assertGreater((slots[1]["norm_box"][0] + slots[1]["norm_box"][2]) * 0.5, 0.5)

    def test_unified_crop_sync_m1_to_m4_and_unverified_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            img = root / "p001.jpg"
            Image.new("RGB", (1000, 1400), (255, 255, 255)).save(img, format="JPEG")
            boxes = [
                {"cls": 0, "box": [20, 40, 100, 360], "source": "yolo", "verified": True},
                {"cls": 4, "box": [100, 400, 900, 1200], "source": "yolo", "verified": True},
                # Verified M3 thin single-row box (height 20px -> must survive via thin padding!)
                {"cls": 5, "box": [120, 500, 860, 520], "source": "vlm_api", "verified": True},
                # Verified M4 boxes inside Q1
                {"cls": 7, "box": [130, 502, 170, 518], "source": "vlm_api", "verified": True},
                {"cls": 9, "box": [180, 502, 500, 518], "source": "vlm_api", "verified": True},
                # Unverified API pseudo-box MUST be skipped by only_verified=True gate!
                {"cls": 5, "box": [120, 600, 860, 900], "source": "vlm_api", "verified": False},
            ]
            res = crop_sync.sync_page_to_training_data(
                img, "exam_001", boxes, reviewer="老师A", data_root=root / "data", root_dir=root,
            )
            self.assertTrue(res["synced"])
            self.assertEqual(res["skipped_unverified"], 1)
            self.assertEqual(res["m3_crops"], 1)
            self.assertEqual(res["m4_cropped"], 1)
            self.assertEqual(res["m4_synced"], 1)
            self.assertTrue((root / "data" / "m4" / "images" / "exam_001.填空题区.单题1.jpg").is_file())
            self.assertTrue((root / "data" / "m4" / "log" / "exam_001.填空题区.单题1.log").is_file())

            # Check M3 log only contains the 1 verified block, NOT the unverified one
            st_m3 = box_log.load_state_at(root / "data", "m3", "exam_001.填空题区")
            self.assertEqual(len(st_m3["boxes"]), 1)
            st_m4 = box_log.load_state_at(root / "data", "m4", "exam_001.填空题区.单题1")
            self.assertTrue(st_m4["reviewed"])
            self.assertEqual(sorted(int(b[0]) for b in st_m4["boxes"]), [7, 9])

    def test_switch2_m3_only_transcribe_ignores_m4_and_reuses(self):
        from engine.recognizer_transcribe import transcribe_from_results

        with tempfile.TemporaryDirectory() as tmp:
            rec_dir = Path(tmp) / "recognized"
            (rec_dir / "images").mkdir(parents=True)
            (rec_dir / "pages").mkdir(parents=True)
            img = rec_dir / "images" / "p000.jpg"
            _make_exam_img(img, "A")
            page = {
                "id": "p000", "name": "exam1", "image": "images/p000.jpg",
                "width": 1000, "height": 1400,
                "boxes": [
                    {"cls": 1, "box": [100, 100, 900, 380], "source": "yolo", "verified": False},
                    {"cls": 4, "box": [100, 420, 900, 1300], "source": "yolo", "verified": False},
                    # Two M3 blocks: one yolo, one vlm_api
                    {"cls": 5, "box": [120, 450, 860, 620], "source": "yolo", "verified": False},
                    {"cls": 5, "box": [120, 900, 860, 1260], "source": "vlm_api", "verified": False},
                    # M4 fine boxes MUST NEVER become transcription tiles!
                    {"cls": 7, "box": [130, 920, 180, 960], "source": "vlm_api", "verified": False},
                    {"cls": 9, "box": [200, 920, 600, 970], "source": "vlm_api", "verified": False},
                ],
                "items": [
                    {"id": "p000_000", "page_id": "p000", "kind": "choice", "number": 1, "box": [120, 140, 300, 200], "answer": "A", "status": "已识别", "issues": []},
                ],
            }
            (rec_dir / "pages" / "p000.json").write_text(json.dumps(page, ensure_ascii=False), encoding="utf-8")
            (rec_dir / "results.json").write_text(json.dumps({"pages": [page], "grids": [], "stats": {"detect_only": True}}, ensure_ascii=False), encoding="utf-8")

            called_tile_ids = []

            class FakeClient:
                model = "mock-vlm"
                provider = "mock"
                provider_label = "MockVLM"

                def call(self, grid, single, run_id, schema=None, image_bytes=None):
                    items_out = {}
                    for t in grid["items"]:
                        called_tile_ids.append(t["id"])
                        items_out[t["id"]] = {"question_number": "14", "answers": {"1": {"1": "42"}}}
                    return {"ok": True, "grid": grid["id"], "items": items_out, "errors": {}, "usage": {"prompt_tokens": 500, "completion_tokens": 40}}

            res1 = transcribe_from_results(rec_dir, include_identity=False, client_override=FakeClient())
            self.assertFalse(res1["stats"]["detect_only"])
            # Exactly 2 M3 fill tiles transcribed (M4 cls 7/9 completely ignored; choice preserved!)
            self.assertEqual(len(called_tile_ids), 2)
            p0_items = res1["pages"][0]["items"]
            self.assertEqual([it["kind"] for it in p0_items], ["choice", "fill", "fill"])
            self.assertEqual(res1["stats"]["items_with_transcription"], 2)

            # Second run with only_missing=True reuses both -> 0 new API calls!
            called_tile_ids.clear()
            res2 = transcribe_from_results(rec_dir, only_missing=True, include_identity=False, client_override=FakeClient())
            self.assertEqual(len(called_tile_ids), 0)
            self.assertEqual(res2["stats"]["items_with_transcription"], 2)

    def test_one_to_one_pairing_health_and_dejargonized_schema_v2(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec_dir = Path(tmp) / "recognized"
            (rec_dir / "pages").mkdir(parents=True)
            img = rec_dir / "pages" / "p000.jpg"
            _make_exam_img(img, "A")
            # 选择区 1：2 个题号 + 2 个选项（100% 配对完整）
            # 非选区 1 (z1)：2 个大题号 + 1 个大题框（1 个大题号未配大题框 -> 红色配对缺陷！）
            # 非选区 2 (z2)：1 个大题号 + 1 个大题框（100% 配对完整）
            boxes = [
                {"cls": 1, "box": [100, 100, 900, 380]},
                {"cls": 2, "box": [130, 140, 165, 175]},
                {"cls": 3, "box": [175, 140, 340, 175]},
                {"cls": 2, "box": [130, 210, 165, 245]},
                {"cls": 3, "box": [175, 210, 340, 245]},
                {"cls": 4, "box": [100, 420, 900, 830]},
                {"cls": 6, "box": [125, 455, 160, 490]},
                {"cls": 5, "box": [120, 450, 860, 610]},
                {"cls": 6, "box": [125, 650, 160, 685]},  # 孤儿大题号！
                {"cls": 4, "box": [100, 870, 900, 1310]},
                {"cls": 6, "box": [125, 905, 160, 940]},
                {"cls": 5, "box": [120, 900, 860, 1260]},
            ]
            page = {
                "id": "p000", "name": "pair_demo", "image": "pages/p000.jpg",
                "width": 1000, "height": 1400, "boxes": boxes, "items": [],
            }
            (rec_dir / "results.json").write_text(json.dumps({"pages": [page]}, ensure_ascii=False), encoding="utf-8")

            plan = layout_cluster.build_initial_routing_plan("batch_pair", rec_dir, root=Path(tmp))
            self.assertEqual(plan["schema_version"], 2)
            cl = plan["clusters"][0]
            self.assertEqual(cl["label"], "版面 1")
            self.assertEqual(cl["choice_slots"][0]["display_name"], "选择区 1")
            self.assertEqual(cl["slots"][0]["display_name"], "非选区 1")
            self.assertEqual(cl["slots"][1]["display_name"], "非选区 2")
            self.assertEqual(cl["distill_config"]["input_mode"], "with_ref")

            # M2 100% 配对正常；M3 仅 z1 存在 1 个未配对大题号缺陷，z2 正常
            self.assertEqual(cl["health"]["m2"]["status"], "ok")
            self.assertEqual(cl["health"]["m2"]["rep_paired"], 2)
            self.assertEqual(cl["health"]["m3"]["status"], "defect")
            self.assertEqual(cl["health"]["m3"]["defective_slots"], ["z1"])
            self.assertEqual(cl["slots"][0]["health"]["unmatched_num"], 1)
            self.assertEqual(cl["slots"][1]["health"]["status"], "ok")

            # evaluate_page_health 返回精确孤儿框坐标供画布标红
            ev = layout_cluster.evaluate_page_health(page, cl["choice_slots"], cl["slots"])
            self.assertEqual(len(ev["orphan_boxes"]), 1)
            self.assertEqual(ev["orphan_boxes"][0]["cls"], 6)
            self.assertEqual(ev["orphan_boxes"][0]["slot_id"], "z1")

    def test_m2_extra_option_only_downgrades_to_warn_and_batch_stats_clear(self):
        """选择题全题号 100% 配对、仅部分页多 1 个杂框选项时应降级为温和 warn，且整批统计不与当前页矛盾。"""
        with tempfile.TemporaryDirectory() as tmp:
            rec_dir = Path(tmp) / "recognized"
            (rec_dir / "pages").mkdir(parents=True)
            pages = []
            for idx in range(3):
                pid = f"p{idx:03d}"
                img = rec_dir / "pages" / f"{pid}.jpg"
                _make_exam_img(img, "A")
                boxes = [
                    {"cls": 1, "box": [100, 100, 900, 380]},
                    {"cls": 2, "box": [130, 140, 165, 175]},
                    {"cls": 3, "box": [175, 140, 340, 175]},
                    {"cls": 2, "box": [130, 210, 165, 245]},
                    {"cls": 3, "box": [175, 210, 340, 245]},
                    {"cls": 4, "box": [100, 420, 900, 830]},
                    {"cls": 6, "box": [125, 455, 160, 490]},
                    {"cls": 6, "box": [125, 650, 160, 685]},
                ]
                if idx == 1:
                    # 仅 p001 选择区多 1 个无害印刷字杂框选项（cls=3）
                    boxes.append({"cls": 3, "box": [420, 110, 560, 130]})
                if idx == 0:
                    # p000 非选区 2 个大题框完整；p001 / p002 漏切第 2 个大题框
                    boxes.append({"cls": 5, "box": [120, 450, 860, 610]})
                    boxes.append({"cls": 5, "box": [120, 645, 860, 800]})
                else:
                    boxes.append({"cls": 5, "box": [120, 450, 860, 610]})
                pages.append({
                    "id": pid, "name": pid, "image": f"pages/{pid}.jpg",
                    "width": 1000, "height": 1400, "boxes": boxes, "items": [],
                })
            (rec_dir / "results.json").write_text(json.dumps({"pages": pages}, ensure_ascii=False), encoding="utf-8")

            plan = layout_cluster.build_initial_routing_plan("batch_warn", rec_dir, root=Path(tmp))
            cl = plan["clusters"][0]
            h = cl["health"]
            # M2 必须为温和 warn（不是红灯 defect！），且明确说明 2/2 全配对 + 1/3 页多杂框
            self.assertEqual(h["m2"]["status"], "warn")
            self.assertEqual(h["m2"]["defect_pages"], 0)
            self.assertEqual(h["m2"]["warn_pages"], 1)
            self.assertEqual(h["m2"]["warn_page_ids"], ["p001"])
            self.assertEqual(cl["choice_slots"][0]["health"]["status"], "warn")
            self.assertIn("全配对", cl["choice_slots"][0]["health"]["reason"])
            self.assertIn("1/3", cl["choice_slots"][0]["health"]["reason"])

            # M3 大题号 3/3 页稳定一致，2/3 页缺框，并给出可跳转异常页列表
            self.assertEqual(h["m3"]["status"], "defect")
            self.assertEqual(h["m3"]["qno_consistent_pages"], 3)
            self.assertEqual(h["m3"]["qno_mode"], 2)
            self.assertEqual(h["m3"]["defect_pages"], 2)
            self.assertEqual(h["m3"]["defect_page_ids"], ["p001", "p002"])
            self.assertIn("3/3", h["m3"]["short_stat"])


if __name__ == "__main__":
    unittest.main()
