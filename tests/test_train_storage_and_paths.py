# -*- coding: utf-8 -*-
"""Task 20261202-9 后端专项测试：自定义 training_db_dir 全链路解析、改卷模式 0 创建、迭代静默自动建库、/api/train/storage 与安全清理。

所有测试严格在 tempfile.TemporaryDirectory() 隔离目录内完成，绝不读写仓库真实 data/、models/ 或 train/。
"""
from __future__ import annotations

import csv
import importlib.util
import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.workbench import cli as wb_cli, cli_ops, server as wb_serve, train_bridge  # noqa: E402
from engine import app_config, paths  # noqa: E402
from training import box_log, records, vlm_prelabel  # noqa: E402


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except Exception:
            return exc.code, {"raw": body}


def _make_jpg(path: Path, size: tuple[int, int] = (200, 160)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (248, 248, 248)).save(path, format="JPEG", quality=85)


def _make_png(path: Path, size: tuple[int, int] = (120, 36)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("L", size, 240).save(path, format="PNG")


def _write_reviewed_yolo(data_root: Path, task: str, stem: str, boxes: list[list[float]]) -> Path:
    img_p = data_root / task / "images" / f"{stem}.jpg"
    _make_jpg(img_p)
    box_log.append_event(task, stem, {"e": "review", "boxes": boxes, "reviewer": "测试员"}, data_root=data_root)
    box_log.sync_progress(task, stem, data_root=data_root)
    return img_p


def _load_annotator_module():
    spec = importlib.util.spec_from_file_location("_test_annotator_srv", str(ROOT / "apps" / "annotator" / "server.py"))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class TestTrainStorageAndPaths(unittest.TestCase):
    def test_resolve_training_db_dir_precedence_and_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            # 1) 无 config.json 时回退到 <root>/data，且绝不落盘任何文件或目录
            resolved_default = paths.resolve_training_db_dir(root_dir=root)
            self.assertEqual(resolved_default, (root / "data").resolve())
            self.assertFalse((root / "config.json").exists())
            self.assertFalse((root / "data").exists())

            cfg_info = paths.get_training_db_config(root_dir=root)
            self.assertFalse(cfg_info["is_custom_dir"])
            self.assertTrue(cfg_info["training_db_enabled"])
            self.assertEqual(cfg_info["work_mode"], "grading")
            self.assertFalse((root / "config.json").exists())

            # 2) 配置相对自定义路径 -> 基于 root 解析
            app_config.patch_flat_workbench_config({"training_db_dir": "custom_rel_db"}, root=root)
            resolved_rel = paths.resolve_training_db_dir(root_dir=root)
            self.assertEqual(resolved_rel, (root / "custom_rel_db").resolve())
            self.assertFalse(resolved_rel.exists())

            # 3) 配置绝对自定义路径 -> 精确命中
            abs_custom = (root / "ext_drive" / "my_train_db").resolve()
            app_config.patch_flat_workbench_config({"training_db_dir": str(abs_custom)}, root=root)
            self.assertEqual(paths.resolve_training_db_dir(root_dir=root), abs_custom)
            self.assertEqual(paths.m_dir("m3", root_dir=root), abs_custom / "m3")
            self.assertEqual(paths.m_images("m4", root_dir=root), abs_custom / "m4" / "images")
            self.assertEqual(paths.m_progress("m1", root_dir=root), abs_custom / "m1" / "progress.csv")
            self.assertFalse(abs_custom.exists())

            # 4) 显式 override 优先级高于 config.json
            explicit_dir = (root / "explicit_override").resolve()
            self.assertEqual(
                paths.resolve_training_db_dir(override=explicit_dir, root_dir=root),
                explicit_dir,
            )
            self.assertEqual(
                paths.resolve_training_db_dir(override="rel_override", root_dir=root),
                (root / "rel_override").resolve(),
            )
            self.assertFalse(explicit_dir.exists())

    def test_strict_grade_mode_zero_dir_creation_and_iterate_atomic_auto_init(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            batches_root = root / "batches"
            custom_db = (root / "isolated_custom_db").resolve()
            app_config.patch_flat_workbench_config(
                {"work_mode": "grading", "training_db_dir": str(custom_db), "training_db_enabled": True},
                root=root,
                batches_root=batches_root,
            )

            state = wb_serve.WorkbenchState(root=root, batches_root=batches_root, port=0)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), wb_serve.make_handler(state))
            state.port = srv.server_port
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            base = f"http://127.0.0.1:{state.port}"
            try:
                # 1) 改卷模式下全部只读接口与配置保存均不得创建 data/ 或 custom_db/
                for ep in ("/api/overview", "/api/train/overview", "/api/train/storage", "/api/training-db", "/api/train/config"):
                    code, body = _http_json(f"{base}{ep}")
                    self.assertEqual(code, 200, f"{ep} returned {code}: {body}")

                code, prev_r = _http_json(f"{base}/api/train/strategy-preview", "POST", {"task": "m1"})
                self.assertEqual(code, 200)
                self.assertTrue(prev_r["ok"])

                # 改卷模式下即使调用 /api/train/config 修改目录也严格 0 创建
                custom_db_2 = (root / "isolated_custom_db_2").resolve()
                code, cfg_g = _http_json(
                    f"{base}/api/train/config",
                    "POST",
                    {"training_db_dir": str(custom_db_2), "training_db_enabled": True},
                )
                self.assertEqual(code, 200)
                self.assertTrue(cfg_g["is_custom_dir"])
                self.assertFalse((root / "data").exists())
                self.assertFalse(custom_db.exists())
                self.assertFalse(custom_db_2.exists())

                # 校验不存在目录时 /api/train/storage 返回干净 0 字节与完整契约结构
                code, st_empty = _http_json(f"{base}/api/train/storage")
                self.assertEqual(code, 200)
                self.assertTrue(st_empty["ok"])
                self.assertEqual(st_empty["training_db_dir"], str(custom_db_2))
                self.assertTrue(st_empty["is_custom_dir"])
                self.assertTrue(st_empty["training_db_enabled"])
                self.assertEqual(st_empty["total_bytes"], 0)
                self.assertEqual(st_empty["total_reviewed"], 0)
                self.assertEqual(set(st_empty["breakdown"]["data"]["tasks"].keys()), {"m1", "m2", "m3", "m4", "choice"})
                self.assertEqual(st_empty["cleanable"]["total_reclaimable_bytes"], 0)
                self.assertEqual(st_empty["protected_weights"], [])
                self.assertFalse((root / "data").exists())
                self.assertFalse(custom_db_2.exists())

                # 2) 切换到迭代模式 + 启用回流保存目录 -> 原子静默初始化完整子目录结构
                code, _ = _http_json(f"{base}/api/config", "POST", {"work_mode": "iteration"})
                self.assertEqual(code, 200)
                code, cfg_it = _http_json(
                    f"{base}/api/train/config",
                    "POST",
                    {"training_db_dir": str(custom_db_2), "training_db_enabled": True},
                )
                self.assertEqual(code, 200)
                for task in ("m1", "m2", "m3", "m4"):
                    self.assertTrue((custom_db_2 / task / "images").is_dir())
                    self.assertTrue((custom_db_2 / task / "log").is_dir())
                self.assertTrue((custom_db_2 / "choice" / "images").is_dir())
                self.assertTrue((custom_db_2 / "choice" / "increments").is_dir())
                # 默认 <root>/data 仍从未创建！
                self.assertFalse((root / "data").exists())
            finally:
                state._stop_event.set()
                srv.shutdown()
                srv.server_close()

            # 3) ensure_training_db_layout 按需单任务幂等建库与非法任务拦截
            partial_db = (root / "partial_db").resolve()
            out_p = paths.ensure_training_db_layout(partial_db, tasks=("m4",))
            self.assertEqual(out_p, partial_db)
            self.assertTrue((partial_db / "m4" / "images").is_dir())
            self.assertTrue((partial_db / "m4" / "log").is_dir())
            self.assertFalse((partial_db / "m1").exists())
            # 幂等重入
            self.assertEqual(paths.ensure_training_db_layout(partial_db, tasks=("m4",)), partial_db)
            with self.assertRaises(ValueError):
                paths.ensure_training_db_layout(partial_db, tasks=("../evil",))

    def test_custom_training_db_dir_full_chain_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            batches_root = root / "batches"
            custom_db = (root / "external_db_root").resolve()
            app_config.patch_flat_workbench_config(
                {"work_mode": "iteration", "training_db_dir": str(custom_db), "training_db_enabled": True},
                root=root,
                batches_root=batches_root,
            )

            # 构造一个含 2 页已确认审阅结果的批次
            batch_dir = batches_root / "batch_custom_e2e"
            rec_dir = batch_dir / "recognized"
            (rec_dir / "pages").mkdir(parents=True)
            for idx in (1, 2):
                _make_jpg(rec_dir / "pages" / f"p00{idx}.jpg", (1000, 1400))
            boxes_p1 = [
                {"cls": 0, "box": [40, 30, 380, 120], "verified": True},
                {"cls": 1, "box": [40, 160, 960, 520], "verified": True},
                {"cls": 2, "box": [60, 180, 140, 240], "verified": True},
                {"cls": 3, "box": [150, 180, 520, 240], "verified": True},
                {"cls": 4, "box": [40, 560, 960, 1340], "verified": True},
                {"cls": 5, "box": [60, 600, 920, 940], "verified": True},
                {"cls": 6, "box": [65, 605, 130, 665], "verified": True},
                {"cls": 7, "box": [100, 680, 160, 740], "verified": True},
                {"cls": 9, "box": [180, 680, 620, 750], "verified": True},
            ]
            boxes_p2 = [
                {"cls": 0, "box": [40, 30, 380, 120], "verified": True},
                {"cls": 4, "box": [40, 560, 960, 1340], "verified": True},
                {"cls": 5, "box": [60, 600, 920, 960], "verified": True},
            ]
            records.write_json(batches_root / "active_batch.json", {"batch_id": "batch_custom_e2e"})
            records.write_json(batch_dir / "batch.json", {
                "batch_id": "batch_custom_e2e",
                "name": "自定义目录全链路测试",
                "subject": "物理",
                "batch_dir": str(batch_dir),
                "images_dir": str(batch_dir / "images"),
                "recognize_dir": str(rec_dir),
                "total_images": 2,
            })
            records.write_json(rec_dir / "results.json", {
                "pages": [
                    {"id": "p001", "name": "20261202_phys_0001", "image": "pages/p001.jpg", "width": 1000, "height": 1400, "boxes": boxes_p1, "items": []},
                    {"id": "p002", "name": "20261202_phys_0002", "image": "pages/p002.jpg", "width": 1000, "height": 1400, "boxes": boxes_p2, "items": []},
                ]
            })
            records.write_json(rec_dir / "feedback.json", {
                "items": {
                    "p001": {"label": "已确认", "reviewer": "老师A", "boxes": boxes_p1},
                    "p002": {"label": "已确认", "reviewer": "老师B", "boxes": boxes_p2},
                }
            })

            # 1) 批次同步 -> 写入 custom_db，绝不创建 <root>/data
            sync_res = train_bridge.sync_batch_to_training_data(root=root, batches_root=batches_root)
            self.assertTrue(sync_res["ok"])
            self.assertEqual(sync_res["training_db_dir"], str(custom_db))
            self.assertEqual(sync_res["m1_synced"], 2)
            self.assertEqual(sync_res["m2_synced"], 1)
            self.assertEqual(sync_res["m3_synced"], 2)
            self.assertGreaterEqual(sync_res["m4_synced"], 1)
            self.assertTrue((custom_db / "m1" / "images" / "20261202_phys_0001.jpg").is_file())
            self.assertTrue((custom_db / "m1" / "log" / "20261202_phys_0001.log").is_file())
            self.assertTrue((custom_db / "m4" / "log" / "20261202_phys_0001.填空题区.单题1.log").is_file())
            self.assertFalse((root / "data").exists())

            # 2) M4 切图 + VLM 预标注 -> 全链路走 custom_db
            # 给 p002 留一张未切/待预标的 M4 单题（删除其日志或新增已审 M3）
            _write_reviewed_yolo(custom_db, "m3", "20261202_phys_0003.填空题区", [[5, 0.5, 0.5, 0.8, 0.4]])
            prep_res = vlm_prelabel.prepare_m4_crops_from_m3(root=root, only_reviewed=True)
            self.assertTrue(prep_res["ok"])
            self.assertGreaterEqual(prep_res["created"], 1)
            self.assertTrue((custom_db / "m4" / "images" / "20261202_phys_0003.填空题区.单题1.jpg").is_file())
            self.assertFalse((root / "data").exists())

            def fake_tx(cfg, prompt, user_text, img_bytes):
                return {
                    "ms": 5.0,
                    "usage": {"prompt_tokens": 200, "completion_tokens": 20},
                    "content": json.dumps({"sub_no": [[20, 20, 90, 90]], "blank": [[120, 20, 480, 100]]}),
                }

            with mock.patch.object(
                vlm_prelabel,
                "lookup_model_price",
                return_value={"input_per_m": 0.8, "output_per_m": 2.7, "cache_hit_per_m": 0.16},
            ):
                pre_res = vlm_prelabel.run_prelabel("m4", root=root, engine="vlm_api", concurrency=1, transport=fake_tx)
            self.assertTrue(pre_res["ok"])
            self.assertGreaterEqual(pre_res["succeeded"], 1)
            st_m4 = box_log.load_state_at(custom_db, "m4", "20261202_phys_0003.填空题区.单题1")
            self.assertEqual(st_m4["pred_source"], "vlm_api")
            self.assertFalse(st_m4["reviewed"])
            self.assertFalse((root / "data").exists())

            # 3) 写入 choice 样本到 custom_db/choice 并验证 overview / preview / choice 快照
            choice_dir = custom_db / "choice"
            (choice_dir / "images").mkdir(parents=True, exist_ok=True)
            (choice_dir / "log").mkdir(parents=True, exist_ok=True)
            manifest_rows = []
            for idx in range(1, 55):
                stem = f"2026.1.{idx:04d}.物理.选择题区"
                fname = f"{stem}_001.png"
                _make_png(choice_dir / "images" / fname)
                manifest_rows.append({"stem": stem, "row": "1"})
                (choice_dir / "log" / f"{stem}_001.log").write_text(
                    json.dumps({"时间": "2026-12-02 10:00:00", "事件": "审核", "答案": "A"}, ensure_ascii=False) + "\n",
                    encoding="utf-8-sig",
                )
            with (choice_dir / "manifest.csv").open("w", encoding="utf-8-sig", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=["stem", "row"])
                w.writeheader()
                w.writerows(manifest_rows)

            ov = train_bridge.get_training_overview(root=root, batches_root=batches_root)
            self.assertEqual(ov["training_db_dir"], str(custom_db))
            self.assertTrue(ov["is_custom_dir"])
            by_task = {m["task"]: m for m in ov["modules"]}
            self.assertEqual(by_task["m1"]["dataset"]["reviewed"], 2)
            self.assertEqual(by_task["m3"]["dataset"]["reviewed"], 3)
            self.assertEqual(by_task["m4"]["dataset"]["api_pending"], 2)
            self.assertEqual(by_task["choice"]["dataset"]["reviewed"], 54)
            self.assertTrue(by_task["choice"]["dataset"]["ready"])

            preview = train_bridge.plan_training_preview("m1", root=root, batches_root=batches_root)
            self.assertEqual(preview["dataset"]["reviewed"], 2)

            # 4) YOLO 快照 & Choice CNN 快照均直接读取 custom_db
            train_dir = root / "train"
            run_m1 = train_dir / "m1_custom_snap"
            run_m1.mkdir(parents=True)
            (root / "models" / "pretrained").mkdir(parents=True)
            (root / "models" / "pretrained" / "yolo11n.pt").write_bytes(b"fake-yolo11n")
            audit_m1 = train_bridge.create_yolo_workbench_snapshot(
                "m1",
                run_m1,
                root_dir=root,
                train_root=train_dir,
            )
            self.assertEqual(audit_m1["counts"]["train"] + audit_m1["counts"]["val"], 2)
            tr_list = (run_m1 / "dataset_snapshot" / "train_list.txt").read_text(encoding="utf-8")
            self.assertIn(str(custom_db), tr_list)

            run_choice = train_dir / "choice_custom_snap"
            run_choice.mkdir(parents=True)
            audit_ch = train_bridge.create_choice_workbench_snapshot(run_choice, root_dir=root)
            self.assertEqual(audit_ch["counts"]["train"] + audit_ch["counts"]["val"], 54)

            # 5) 8900 标注服务路由与列表读取走 custom_db
            ann_mod = _load_annotator_module()
            self.assertEqual(
                ann_mod.resolve_annotator_target_dir(None, root_dir=root),
                (custom_db / "m1").resolve(),
            )
            # 兼容旧调用方传 <root>/data/m3 时自动重定向至 custom_db/m3
            self.assertEqual(
                ann_mod.resolve_annotator_target_dir(str(root / "data" / "m3"), root_dir=root),
                (custom_db / "m3").resolve(),
            )
            # 显式传入无关独立路径则原样保留
            other_dir = (root / "explicit_other" / "m2").resolve()
            self.assertEqual(
                ann_mod.resolve_annotator_target_dir(str(other_dir), root_dir=root),
                other_dir,
            )
            old_state_data = ann_mod.STATE["data"]
            try:
                ann_mod.STATE["data"] = str(custom_db / "m1")
                ann_mod.EDIT_CACHE.clear()
                lst = ann_mod.api_list()
                self.assertEqual(lst["total"], 2)
                self.assertEqual(lst["reviewed"], 2)
            finally:
                ann_mod.STATE["data"] = old_state_data
                ann_mod.EDIT_CACHE.clear()

            self.assertFalse((root / "data").exists())

    def test_storage_stats_and_safe_cleanup_with_hard_safety_locks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            batches_root = root / "batches"
            custom_db = (root / "db_for_storage").resolve()
            app_config.patch_flat_workbench_config(
                {"work_mode": "iteration", "training_db_dir": str(custom_db), "training_db_enabled": True},
                root=root,
                batches_root=batches_root,
            )

            # 1) 构造 data 样本
            _write_reviewed_yolo(custom_db, "m1", "2026.1.0001.物理", [[0, 0.2, 0.1, 0.3, 0.1]])
            _write_reviewed_yolo(custom_db, "m1", "2026.1.0002.物理", [[0, 0.2, 0.1, 0.3, 0.1]])
            _write_reviewed_yolo(custom_db, "m4", "2026.1.0001.物理.填空题区.单题1", [[9, 0.5, 0.5, 0.5, 0.2]])

            # 2) 构造 models/（线上、回退、预训练、对比、存活引用候选、重复/孤立候选）
            models = root / "models"
            for d in ("m1", "m2", "m3", "cnn", "pretrained", "对比/m3"):
                (models / d).mkdir(parents=True, exist_ok=True)

            active_m1_bytes = b"ACTIVE-M1-WEIGHT-PAYLOAD-" * 100  # 2500 B
            (models / "m1" / "m1.pt").write_bytes(active_m1_bytes)
            (models / "m1" / "current.pt").write_bytes(b"CURRENT-PT-" * 80)
            (models / "m1" / "m1_deployed_cand.pt").write_bytes(active_m1_bytes)
            (models / "m1" / "prev.pt").write_bytes(b"PREV-PT-" * 60)
            (models / "m1" / "rollback_20261201.pt").write_bytes(b"ROLLBACK-PT-" * 60)
            (models / "m1" / "m1_prev_backup.pt").write_bytes(b"PREV-BACKUP-" * 60)
            (models / "m2" / "m2_prev_ref.pt").write_bytes(b"M2-PREV-REF-" * 60)
            (models / "cnn" / "choice.pt").write_bytes(b"CHOICE-PT-" * 60)
            (models / "cnn" / "choice_mark_cnn.pt").write_bytes(b"CHOICE-MARK-CNN-" * 60)
            (models / "pretrained" / "yolo11n.pt").write_bytes(b"PRETRAINED-YOLO11N-" * 80)
            (models / "对比" / "m3" / "exp_compare.pt").write_bytes(b"COMPARE-WEIGHT-" * 80)

            # 存活成功 run 引用的唯一候选（在 run 删除前不应被当成重复/孤立候选）
            surviving_cand = models / "m3" / "m3_surviving_cand.pt"
            surviving_cand.write_bytes(b"UNIQUE-M3-CANDIDATE-" * 110)

            # 应被清理的重复/孤立候选
            dup_of_current = models / "m1" / "m1_dup_of_current.pt"
            dup_of_current.write_bytes(active_m1_bytes)
            orphan_cand = models / "m1" / "m1_orphan_unused.pt"
            orphan_cand.write_bytes(b"ORPHAN-CANDIDATE-BYTES-" * 90)

            m1_dep_sha = records.sha(models / "m1" / "m1_deployed_cand.pt")
            m1_prev_sha = records.sha(models / "m1" / "m1_prev_backup.pt")
            records.write_json(models / "current.json", {
                "m1": {
                    "task": "m1",
                    "path": "models/m1/m1_deployed_cand.pt",
                    "alias": "models/m1/m1.pt",
                    "sha256": m1_dep_sha,
                    "run": str(root / "train" / "m1_deployed_ok"),
                },
                "m2": {
                    "task": "m2",
                    "path": "models/m2/m2.pt",
                    "previous": {"path": "models/m2/m2_prev_ref.pt"},
                },
            })
            records.write_json(models / "current.prev.json", {
                "m1": {
                    "task": "m1",
                    "path": "models/m1/m1_prev_backup.pt",
                    "sha256": m1_prev_sha,
                    "run": str(root / "train" / "m1_rollback_ok"),
                }
            })

            # 3) 构造 train/ 下 6 种状态的 run
            train_root = root / "train"
            # (a) 运行中 run
            r_running = train_root / "m1_running_job"
            (r_running / "weights").mkdir(parents=True)
            records.write_json(r_running / "launch.json", {"task": "m1"})
            records.write_json(r_running / "heartbeat.json", {"status": "running"})
            (r_running / "weights" / "last.pt").write_bytes(b"RUNNING-LAST-" * 200)

            # (b) 已部署成功 run（含冗余 last.pt）
            r_deployed = train_root / "m1_deployed_ok"
            (r_deployed / "weights").mkdir(parents=True)
            records.write_json(r_deployed / "launch.json", {"task": "m1"})
            records.write_json(r_deployed / "exit_status.json", {"returncode": 0})
            records.write_json(r_deployed / "completion_check.json", {
                "success": True,
                "candidate": {"task": "m1", "path": "models/m1/m1_deployed_cand.pt", "sha256": m1_dep_sha},
            })
            (r_deployed / "weights" / "best.pt").write_bytes(b"DEPLOYED-BEST-" * 100)
            (r_deployed / "weights" / "last.pt").write_bytes(b"DEPLOYED-STALE-LAST-" * 150)

            # (c) 回退备份关联 run
            r_rollback = train_root / "m1_rollback_ok"
            (r_rollback / "weights").mkdir(parents=True)
            records.write_json(r_rollback / "launch.json", {"task": "m1"})
            records.write_json(r_rollback / "exit_status.json", {"returncode": 0})
            records.write_json(r_rollback / "completion_check.json", {
                "success": True,
                "candidate": {"task": "m1", "path": "models/m1/m1_prev_backup.pt", "sha256": m1_prev_sha},
            })

            # (d) 失败 run（含 last.pt，绝不可与 stale_last_pt 双重计数）
            r_failed = train_root / "m1_failed_run"
            (r_failed / "weights").mkdir(parents=True)
            records.write_json(r_failed / "launch.json", {"task": "m1"})
            records.write_json(r_failed / "exit_status.json", {"returncode": 1})
            records.write_json(r_failed / "completion_check.json", {"success": False, "error": "OOM"})
            (r_failed / "weights" / "last.pt").write_bytes(b"FAILED-LAST-" * 120)

            # (e) 中止 run
            r_aborted = train_root / "m2_aborted_run"
            r_aborted.mkdir(parents=True)
            records.write_json(r_aborted / "launch.json", {"task": "m2"})
            records.write_json(r_aborted / "manual_stop.json", {"stopped": True})
            (r_aborted / "train.log").write_bytes(b"aborted log" * 100)

            # (f) 已完成但未部署/非回退的普通历史 run（可由显式 run_ids 删除，且有冗余 last.pt）
            r_unused = train_root / "m3_old_unused_ok"
            (r_unused / "weights").mkdir(parents=True)
            records.write_json(r_unused / "launch.json", {"task": "m3"})
            records.write_json(r_unused / "exit_status.json", {"returncode": 0})
            records.write_json(r_unused / "completion_check.json", {
                "success": True,
                "candidate": {"task": "m3", "path": "models/m3/m3_surviving_cand.pt", "sha256": records.sha(surviving_cand)},
            })
            (r_unused / "weights" / "last.pt").write_bytes(b"UNUSED-STALE-LAST-" * 100)

            # 启动隔离 HTTP 服务验证 GET /api/train/storage 与 POST /api/train/storage/clean
            state = wb_serve.WorkbenchState(root=root, batches_root=batches_root, port=0)
            state.train_job["running"] = True
            state.train_job["run"] = "m1_running_job"
            srv = ThreadingHTTPServer(("127.0.0.1", 0), wb_serve.make_handler(state))
            state.port = srv.server_port
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            base = f"http://127.0.0.1:{state.port}"
            try:
                # 4) 验证 GET /api/train/storage 精确契约与统计
                code, st = _http_json(f"{base}/api/train/storage")
                self.assertEqual(code, 200)
                self.assertTrue(st["ok"])
                self.assertEqual(st["training_db_dir"], str(custom_db))
                self.assertTrue(st["is_custom_dir"])
                self.assertEqual(st["total_reviewed"], 3)
                self.assertEqual(st["breakdown"]["data"]["tasks"]["m1"]["reviewed"], 2)
                self.assertEqual(st["breakdown"]["data"]["tasks"]["m4"]["reviewed"], 1)
                self.assertGreater(st["breakdown"]["data"]["bytes"], 0)
                self.assertEqual(st["breakdown"]["train"]["run_count"], 6)
                self.assertEqual(st["breakdown"]["train"]["failed_run_count"], 2)
                self.assertEqual(st["breakdown"]["train"]["stale_last_pt_count"], 2)

                failed_ids = {x["run_id"] for x in st["cleanable"]["failed_runs"]["items"]}
                self.assertEqual(failed_ids, {"m1_failed_run", "m2_aborted_run"})

                stale_runs = {x["run_id"] for x in st["cleanable"]["stale_last_pt"]["items"]}
                self.assertEqual(stale_runs, {"m1_deployed_ok", "m3_old_unused_ok"})
                # 正在运行的 m1_running_job 与已算入 failed_runs 的 m1_failed_run 绝不出现在 stale_last_pt
                self.assertNotIn("m1_running_job", stale_runs)
                self.assertNotIn("m1_failed_run", stale_runs)

                dup_paths = {x["path"] for x in st["cleanable"]["duplicate_candidates"]["items"]}
                self.assertEqual(dup_paths, {"models/m1/m1_dup_of_current.pt", "models/m1/m1_orphan_unused.pt"})
                self.assertNotIn("models/m3/m3_surviving_cand.pt", dup_paths)

                # total_reclaimable_bytes 严格等于三类之和且等于 total_bytes 子集
                cl = st["cleanable"]
                self.assertEqual(
                    cl["total_reclaimable_bytes"],
                    cl["failed_runs"]["bytes"] + cl["stale_last_pt"]["bytes"] + cl["duplicate_candidates"]["bytes"],
                )
                self.assertEqual(
                    st["total_bytes"],
                    st["breakdown"]["data"]["bytes"] + st["breakdown"]["train"]["bytes"] + st["breakdown"]["models"]["bytes"],
                )
                self.assertIn("models/m1/m1.pt", st["protected_weights"])
                self.assertIn("models/m1/current.pt", st["protected_weights"])
                self.assertIn("models/cnn/choice_mark_cnn.pt", st["protected_weights"])
                self.assertIn("models/m1/prev.pt", st["protected_weights"])
                self.assertIn("models/m1/rollback_20261201.pt", st["protected_weights"])
                self.assertIn("models/m2/m2_prev_ref.pt", st["protected_weights"])
                self.assertIn("models/pretrained/yolo11n.pt", st["protected_weights"])
                self.assertIn("models/对比/m3/exp_compare.pt", st["protected_weights"])

                # 校验 GET /api/train/overview 中 run 受保护标记
                code_ov, ov_r = _http_json(f"{base}/api/train/overview")
                self.assertEqual(code_ov, 200)
                run_map = {r["run"]: r for r in ov_r["runs"]}
                self.assertTrue(run_map["m1_running_job"]["is_protected"])
                self.assertTrue(run_map["m1_deployed_ok"]["is_protected"])
                self.assertTrue(run_map["m1_rollback_ok"]["is_protected"])
                self.assertFalse(run_map["m3_old_unused_ok"]["is_protected"])
                self.assertTrue(run_map["m3_old_unused_ok"]["can_delete"])

                # 5) 执行全量安全清理 + 攻击性路径穿越 / 受保护 run_ids 测试
                code, clean_r = _http_json(f"{base}/api/train/storage/clean", "POST", {
                    "clean_failed_runs": True,
                    "clean_stale_last_pt": True,
                    "clean_duplicate_candidates": True,
                    "run_ids": [
                        "../models",
                        "..\\data",
                        "sub/nested",
                        "m1_running_job",
                        "m1_deployed_ok",
                        "m1_rollback_ok",
                        "does_not_exist",
                        "m3_old_unused_ok",
                    ],
                })
                self.assertEqual(code, 200)
                self.assertTrue(clean_r["ok"])
                self.assertGreater(clean_r["freed_bytes"], 0)
                self.assertEqual(clean_r["deleted_count"], len(clean_r["deleted"]))
                self.assertIn("storage", clean_r)

                skipped_labels = {s["label"] for s in clean_r["skipped"]}
                for must_skip in ("../models", "..\\data", "sub/nested", "m1_running_job", "m1_deployed_ok", "m1_rollback_ok", "does_not_exist"):
                    self.assertIn(must_skip, skipped_labels)

                # 确认所有目标垃圾均已被清理
                self.assertFalse(r_failed.exists())
                self.assertFalse(r_aborted.exists())
                self.assertFalse(r_unused.exists())
                self.assertFalse((r_deployed / "weights" / "last.pt").exists())
                self.assertFalse(dup_of_current.exists())
                self.assertFalse(orphan_cand.exists())
                # r_unused 被删后，原先仅由它引用的 m3_surviving_cand.pt 也随之被安全回收
                self.assertFalse(surviving_cand.exists())

                # 硬性安全锁：全部受保护对象必须完好无损！
                self.assertTrue(r_running.is_dir())
                self.assertTrue((r_running / "weights" / "last.pt").is_file())
                self.assertTrue(r_deployed.is_dir())
                self.assertTrue((r_deployed / "weights" / "best.pt").is_file())
                self.assertTrue(r_rollback.is_dir())
                for must_keep in (
                    models / "m1" / "m1.pt",
                    models / "m1" / "current.pt",
                    models / "m1" / "m1_deployed_cand.pt",
                    models / "m1" / "prev.pt",
                    models / "m1" / "rollback_20261201.pt",
                    models / "m1" / "m1_prev_backup.pt",
                    models / "m2" / "m2_prev_ref.pt",
                    models / "cnn" / "choice.pt",
                    models / "cnn" / "choice_mark_cnn.pt",
                    models / "pretrained" / "yolo11n.pt",
                    models / "对比" / "m3" / "exp_compare.pt",
                    custom_db / "m1" / "images" / "2026.1.0001.物理.jpg",
                ):
                    self.assertTrue(must_keep.is_file(), f"Protected weight unexpectedly deleted: {must_keep}")

                # 清理后的刷新 storage 显示可回收归零
                self.assertEqual(clean_r["storage"]["cleanable"]["total_reclaimable_bytes"], 0)
                self.assertEqual(clean_r["storage"]["breakdown"]["train"]["run_count"], 3)

                # 非法 run_ids 类型返回 400
                code_bad, _ = _http_json(f"{base}/api/train/storage/clean", "POST", {"run_ids": "not-a-list"})
                self.assertEqual(code_bad, 400)
            finally:
                state._stop_event.set()
                srv.shutdown()
                srv.server_close()

    def test_cli_train_storage_and_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            r_fail = root / "train" / "m1_cli_failed"
            r_fail.mkdir(parents=True)
            records.write_json(r_fail / "launch.json", {"task": "m1"})
            records.write_json(r_fail / "exit_status.json", {"returncode": 2})
            (r_fail / "train.log").write_bytes(b"fail" * 100)

            buf = io.StringIO()
            with mock.patch.object(cli_ops, "ROOT", root), \
                 mock.patch.object(cli_ops, "_hub_alive", return_value=False), \
                 mock.patch.object(sys, "argv", ["workbench", "train", "storage", "--json"]), \
                 mock.patch("sys.stdout", buf):
                rc = wb_cli.main()
            self.assertEqual(rc, 0)
            out_st = json.loads(buf.getvalue())
            self.assertTrue(out_st["ok"])
            self.assertEqual(out_st["data"]["cleanable"]["failed_runs"]["count"], 1)

            buf2 = io.StringIO()
            with mock.patch.object(cli_ops, "ROOT", root), \
                 mock.patch.object(cli_ops, "_hub_alive", return_value=False), \
                 mock.patch.object(sys, "argv", ["workbench", "train", "clean", "--failed-runs", "--json"]), \
                 mock.patch("sys.stdout", buf2):
                rc2 = wb_cli.main()
            self.assertEqual(rc2, 0)
            out_cl = json.loads(buf2.getvalue())
            self.assertTrue(out_cl["ok"])
            self.assertEqual(out_cl["data"]["deleted_count"], 1)
            self.assertFalse(r_fail.exists())
            # 确认纯命令行查询/清理从未误建 data/
            self.assertFalse((root / "data").exists())


if __name__ == "__main__":
    unittest.main()
