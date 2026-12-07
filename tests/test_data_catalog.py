# -*- coding: utf-8 -*-
"""中文数据总表（data/catalog.csv）、批次登记表（data/batches_meta.json）与标准入库模块单元测试。"""
from __future__ import annotations

import csv
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image

from engine import data_catalog
from training import box_log, ingest_batch


def _make_jpeg_bytes(color: tuple[int, int, int], size: tuple[int, int] = (320, 240)) -> bytes:
    im = Image.new("RGB", size, color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class DataCatalogTests(unittest.TestCase):
    def test_catalog_chinese_headers_decoupled_lookup_and_privacy_sanitization(self):
        with tempfile.TemporaryDirectory(prefix="ag_cat_test_") as td:
            data_root = Path(td) / "data"
            data_catalog.write_batches_meta(
                [
                    {
                        "批次编号": "B001",
                        "显示名称": "示例扫描卷",
                        "入库日期": "2026-10-21",
                        "入库时间": "2026-10-21 14:00:00",
                        "采集时间段": "2026-10-13 ~ 2026-10-14",
                        "来源方式": "高速扫描仪",
                        "用途": "训练主库",
                        "说明": "单元测试用批次",
                    }
                ],
                data_root=data_root,
            )
            data_catalog.write_catalog(
                [
                    {
                        "图名": "opaque_id_0001",
                        "批次": "B001",
                        "学科": "道德与法治",
                        "采集时间": "2026-10-14 09:00:00",
                        "入库时间": "2026-10-21 14:00:00",
                        "来源方式": "高速扫描仪",
                        "扫描小节": "20261014090000",
                        "正反面": "A面",
                        "宽": "1600",
                        "高": "1100",
                        "文件指纹": "abc123",
                        "重复于": "",
                        "含M1原图": "是",
                        "原始来源": "sn_道德与法治_13812345678_20261014090000_0001_A.jpg",
                        "原图名": "legacy_001",
                        "备注": "",
                    },
                    {
                        "图名": "opaque_id_0002",
                        "批次": "B001",
                        "学科": "历史",
                        "采集时间": "2026-10-14 09:01:00",
                        "入库时间": "2026-10-21 14:00:00",
                        "来源方式": "高速扫描仪",
                        "扫描小节": "20261014090000",
                        "正反面": "B面",
                        "宽": "1600",
                        "高": "1100",
                        "文件指纹": "abc123",
                        "重复于": "opaque_id_0001",
                        "含M1原图": "是",
                        "原始来源": "wxid_demo123/test.jpg",
                        "原图名": "legacy_002",
                        "备注": "重复副本",
                    },
                ],
                data_root=data_root,
            )

            # 验证 UTF-8-SIG 中文表头与脱敏
            with (data_root / "catalog.csv").open("r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                self.assertEqual(tuple(reader.fieldnames or ()), data_catalog.CATALOG_FIELDS)
                rows = list(reader)
            self.assertEqual(len(rows), 2)
            self.assertNotIn("13812345678", rows[0]["原始来源"])
            self.assertNotIn("wxid_demo123", rows[1]["原始来源"])

            # 验证完全不依赖文件名即可解析母页与各级子图归属
            self.assertEqual(data_catalog.batch_of("opaque_id_0001", data_root=data_root), "B001")
            self.assertEqual(data_catalog.batch_of("opaque_id_0001.选择题区", data_root=data_root), "B001")
            self.assertEqual(data_catalog.batch_of("opaque_id_0001.填空题区.2.单题3", data_root=data_root), "B001")
            self.assertEqual(data_catalog.subject_of("opaque_id_0001.选择题区_005", data_root=data_root), "政治")
            self.assertEqual(data_catalog.subject_of("opaque_id_0002.填空题区", data_root=data_root), "历史")
            self.assertFalse(data_catalog.is_duplicate("opaque_id_0001", data_root=data_root))
            self.assertTrue(data_catalog.is_duplicate("opaque_id_0002.选择题区", data_root=data_root))
            self.assertEqual(data_catalog.duplicate_of("opaque_id_0002", data_root=data_root), "opaque_id_0001")
            self.assertEqual(data_catalog.batch_display_name("B001", data_root=data_root), "示例扫描卷")
            self.assertEqual(data_catalog.next_batch_id(data_root=data_root), "B002")

            # 验证全景中文汇总导出
            (data_root / "m1" / "images").mkdir(parents=True, exist_ok=True)
            (data_root / "m1" / "log").mkdir(parents=True, exist_ok=True)
            (data_root / "m1" / "images" / "opaque_id_0001.jpg").write_bytes(_make_jpeg_bytes((240, 240, 240)))
            box_log.append_event("m1", "opaque_id_0001", {"e": "review", "boxes": [[0, 0.5, 0.5, 0.2, 0.2]]}, data_root=data_root)
            box_log.rebuild_progress("m1", data_root=data_root)

            rep_csv = Path(td) / "full_report.csv"
            res = data_catalog.export_full_report_csv(rep_csv, data_root=data_root)
            self.assertEqual(res["rows"], 2)
            with rep_csv.open("r", encoding="utf-8-sig", newline="") as fh:
                rep_rows = list(csv.DictReader(fh))
            self.assertEqual(rep_rows[0]["批次名称"], "示例扫描卷")
            self.assertTrue(rep_rows[0]["M1审核状态"].startswith("已审"))
            self.assertEqual(rep_rows[1]["重复于"], "opaque_id_0001")

    def test_standard_ingest_batch_zip_and_sha256_dedup(self):
        with tempfile.TemporaryDirectory(prefix="ag_ingest_test_") as td:
            root = Path(td)
            data_root = root / "data"
            zpath = root / "physics_batch.zip"
            img_a = _make_jpeg_bytes((210, 220, 230))
            img_b = _make_jpeg_bytes((190, 210, 200))
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("IMG_20261201_201501.jpg", img_a)
                zf.writestr("IMG_20261201_201505.jpg", img_a)  # exact dup of img_a
                zf.writestr("IMG_20261201_201610.jpg", img_b)

            r1 = ingest_batch.ingest_batch(
                zpath,
                subject="物理",
                source_type="手机拍照",
                display_name="2026年12月物理模拟",
                ingested_date="2026-12-07",
                data_root=data_root,
                auto_orient=False,
                prelabel=False,
            )
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["batch_id"], "B001")
            self.assertEqual(r1["added"], 2)
            self.assertEqual(r1["skipped_duplicates"], 1)
            self.assertEqual(r1["first_stem"], "B001_20261207_物理_0001")
            self.assertEqual(r1["last_stem"], "B001_20261207_物理_0002")
            self.assertTrue((data_root / "m1" / "images" / "B001_20261207_物理_0001.jpg").is_file())
            self.assertTrue((data_root / "m1" / "images" / "B001_20261207_物理_0002.jpg").is_file())

            cat = data_catalog.load_catalog(data_root)
            self.assertEqual(len(cat), 2)
            self.assertEqual(cat["B001_20261207_物理_0001"]["采集时间"], "2026-12-01 20:15:01")
            self.assertEqual(cat["B001_20261207_物理_0002"]["学科"], "物理")

            bm = data_catalog.load_batches_meta(data_root)
            self.assertIn("B001", bm)
            self.assertEqual(bm["B001"]["显示名称"], "2026年12月物理模拟")
            self.assertEqual(bm["B001"]["采集时间段"], "2026-12-01 20:15 ~ 20:16")

            # 二次重复导入同一 zip 应自动全部去重跳过
            r2 = ingest_batch.ingest_batch(
                zpath,
                subject="物理",
                ingested_date="2026-12-07",
                data_root=data_root,
            )
            self.assertEqual(r2["added"], 0)
            self.assertEqual(r2["skipped_duplicates"], 3)


if __name__ == "__main__":
    unittest.main()
