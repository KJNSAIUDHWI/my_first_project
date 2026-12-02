# -*- coding: utf-8 -*-
"""双模训练策略（默认防遗忘微调 + 可选 COCO 全量重训）、Experience Replay、冷启动回退与双验证指标测试。

所有测试均在 tempfile.TemporaryDirectory() 隔离目录内完成，绝不读写仓库真实 data/ 或 models/。
"""
from __future__ import annotations

import csv
import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from collections import Counter
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.workbench import cli as wb_cli, server as wb_serve, train_bridge  # noqa: E402
from training import box_log, records, yolo_snapshot, yolo_trainer  # noqa: E402
from training.grad_guard import GradGuardTrainer  # noqa: E402
from training.snapshot_dataset import SnapshotDataset, build_snapshot_dataset  # noqa: E402


def _make_jpg(path: Path, size: tuple[int, int] = (64, 64)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (245, 245, 245)).save(path, format="JPEG", quality=85)


def _write_reviewed_sample(data_root: Path, task: str, stem: str, boxes: list[list[float]]) -> Path:
    img_path = data_root / task / "images" / f"{stem}.jpg"
    _make_jpg(img_path)
    log_path = data_root / task / "log" / f"{stem}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    ev = {
        "时间": "2026-12-02 10:00:00",
        "事件": "审核",
        "第几轮": 1,
        "结果": "预标注正确",
        "框": box_log.boxes_to_cn(task, boxes),
        "说明": "测试已审",
    }
    log_path.write_text(json.dumps(ev, ensure_ascii=False) + "\n", encoding="utf-8-sig")
    return img_path


def _write_splits_csv(data_root: Path, task: str, rows: list[dict]) -> Path:
    path = data_root / task / "splits.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["new_name", "split", "stage", "group", "subject_original"]
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    return path


class TestTrainingStrategy(unittest.TestCase):
    def test_small_data_finetune_anti_forgetting_defaults_and_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cur_pt = root / "models" / "m3" / "m3.pt"
            pre_pt = root / "models" / "pretrained" / "yolo11s.pt"
            cur_pt.parent.mkdir(parents=True)
            pre_pt.parent.mkdir(parents=True)
            cur_pt.write_bytes(b"fake-current")
            pre_pt.write_bytes(b"fake-pretrained")

            # 默认模式必须是 finetune；无历史大库时启用防遗忘小样本预设
            strat = yolo_snapshot.resolve_yolo_strategy(
                "m3",
                current_weight=cur_pt,
                pretrained_weight=pre_pt,
                total_reviewed=18,
                old_train_count=0,
                new_train_count=15,
            )
            self.assertEqual(strat["requested_train_mode"], "finetune")
            self.assertEqual(strat["effective_train_mode"], "finetune")
            self.assertEqual(strat["regime"], "small_data_finetune")
            self.assertFalse(strat["cold_start_fallback"])
            self.assertEqual(strat["initial_model"], str(cur_pt))

            hp = strat["hyperparams"]
            self.assertAlmostEqual(hp["lr0"], 5e-5, places=9)
            self.assertEqual(hp["freeze"], 10)
            self.assertEqual(hp["epochs"], 25)
            self.assertEqual(hp["patience"], 8)
            self.assertEqual(hp["scale"], 0.0)
            self.assertEqual(hp["translate"], 0.0)
            self.assertEqual(hp["degrees"], 0.0)
            self.assertEqual(hp["fliplr"], 0.0)
            self.assertEqual(hp["flipud"], 0.0)

            # 用户显式覆盖参数生效，且 flipud 仍锁定 0.0
            strat_custom = yolo_snapshot.resolve_yolo_strategy(
                "m1",
                train_mode="finetune",
                current_weight=cur_pt,
                pretrained_weight=pre_pt,
                total_reviewed=20,
                old_train_count=0,
                new_train_count=16,
                lr0=3e-5,
                freeze=6,
                epochs=12,
                patience=5,
            )
            self.assertAlmostEqual(strat_custom["hyperparams"]["lr0"], 3e-5, places=9)
            self.assertEqual(strat_custom["hyperparams"]["freeze"], 6)
            self.assertEqual(strat_custom["hyperparams"]["epochs"], 12)
            self.assertEqual(strat_custom["hyperparams"]["patience"], 5)
            self.assertEqual(strat_custom["hyperparams"]["fliplr"], 0.5)
            self.assertEqual(strat_custom["hyperparams"]["flipud"], 0.0)

            # yolo_trainer 参数解析与 build_train_kwargs 校验
            run_dir = root / "train" / "m3_small_ft"
            run_dir.mkdir(parents=True)
            records.write_json(run_dir / "snapshot_audit.json", {
                "task": "m3",
                "counts": {"train": 15, "val": 3},
                "cohort_counts": {"old_train_total": 0, "new_train": 15},
            })
            ap = yolo_trainer.build_arg_parser()
            args = ap.parse_args([
                "--task", "m3",
                "--data", str(run_dir / "dataset_snapshot" / "data.yaml"),
                "--name", run_dir.name,
                "--device", "cpu",
            ])
            resolved = yolo_trainer.resolve_trainer_config(
                args, run_dir, current_weight_override=cur_pt, pretrained_weight_override=pre_pt
            )
            kwargs = yolo_trainer.build_train_kwargs(args, run_dir, resolved, train_project=root / "train")
            self.assertIs(kwargs["trainer"], GradGuardTrainer)
            self.assertEqual(kwargs["freeze"], 10)
            self.assertAlmostEqual(kwargs["lr0"], 5e-5, places=9)
            self.assertEqual(kwargs["epochs"], 25)
            self.assertEqual(kwargs["patience"], 8)
            self.assertEqual(kwargs["flipud"], 0.0)
            self.assertEqual(kwargs["scale"], 0.0)

            # 严禁开启 flipud
            bad_args = ap.parse_args([
                "--task", "m3",
                "--data", str(run_dir / "dataset_snapshot" / "data.yaml"),
                "--name", run_dir.name,
                "--flipud", "0.5",
            ])
            with self.assertRaises(ValueError):
                yolo_trainer.resolve_trainer_config(
                    bad_args, run_dir, current_weight_override=cur_pt, pretrained_weight_override=pre_pt
                )

    def test_large_history_experience_replay_oversampling_and_zero_parent_leakage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            train_dir = root / "train"
            cur_pt = root / "models" / "m3" / "m3.pt"
            pre_pt = root / "models" / "pretrained" / "yolo11s.pt"
            cur_pt.parent.mkdir(parents=True)
            pre_pt.parent.mkdir(parents=True)
            cur_pt.write_bytes(b"fake-m3-current")
            pre_pt.write_bytes(b"fake-yolo11s")

            # 1) 构造 130 个历史父页（120 train 各含 2 裁图 = 240 张，10 val 固定基线各含 1 裁图 = 10 张）
            splits_rows = []
            baseline_vals = []
            subjects = ["物理", "化学", "数学"]
            for i in range(1, 121):
                g = f"hist_tr_{i:03d}"
                subj = subjects[i % len(subjects)]
                for sub_idx in (1, 2):
                    stem = f"{g}.填空题区{sub_idx}"
                    _write_reviewed_sample(data_dir, "m3", stem, [[5, 0.5, 0.5, 0.6, 0.3]])
                    splits_rows.append({
                        "new_name": stem, "split": "train", "stage": 1,
                        "group": g, "subject_original": subj,
                    })
            for i in range(1, 11):
                g = f"hist_va_{i:03d}"
                stem = f"{g}.填空题区1"
                _write_reviewed_sample(data_dir, "m3", stem, [[5, 0.5, 0.5, 0.6, 0.3]])
                splits_rows.append({
                    "new_name": stem, "split": "val", "stage": 1,
                    "group": g, "subject_original": subjects[i % len(subjects)],
                })
                baseline_vals.append(stem)

            _write_splits_csv(data_dir, "m3", splits_rows)
            records.write_csv(
                data_dir / "m3" / "validation_baseline.csv",
                [{"new_name": n} for n in baseline_vals],
                ["new_name"],
            )

            # 2) 新增 8 个纯新父页（每页 2 张裁图 = 16 张）+ 1 张来自历史 val 父页 hist_va_001 的新裁图（必须锁进 val，绝不泄露到 train！）
            for i in range(1, 9):
                g = f"new_page_{i:03d}"
                for sub_idx in (1, 2):
                    _write_reviewed_sample(data_dir, "m3", f"{g}.填空题区{sub_idx}", [[5, 0.4, 0.4, 0.5, 0.25]])
            sibling_of_hist_val = "hist_va_001.填空题区2"
            _write_reviewed_sample(data_dir, "m3", sibling_of_hist_val, [[5, 0.5, 0.5, 0.5, 0.25]])

            # A. 自动回放混合 + 有界新样本过采样
            run1 = train_dir / "m3_replay_auto"
            run1.mkdir(parents=True)
            audit1 = train_bridge.create_yolo_workbench_snapshot(
                "m3", run1,
                data_root=data_dir, root_dir=root, train_root=train_dir,
                train_mode="finetune",
                current_weight=cur_pt, pretrained_weight=pre_pt,
                replay_ratio=2.0, replay_min_old=60,
            )
            strat1 = audit1["strategy"]
            cc1 = audit1["cohort_counts"]
            self.assertEqual(strat1["effective_train_mode"], "finetune")
            self.assertEqual(strat1["regime"], "replay_finetune")
            self.assertAlmostEqual(strat1["hyperparams"]["lr0"], 8e-5, places=9)
            self.assertEqual(strat1["hyperparams"]["freeze"], 0)
            self.assertTrue(strat1["sampling"]["replay_enabled"])

            # 老数据回放已从 240 张下采样到平衡规模，同时新样本获得 >1 且 <=MAX 的有界重复权重
            self.assertEqual(cc1["old_train_total"], 240)
            self.assertLess(cc1["old_train_selected"], 240)
            self.assertGreaterEqual(cc1["old_train_selected"], 60)
            self.assertGreater(cc1["old_train_replayed_dropped"], 0)
            self.assertGreaterEqual(cc1["new_train_repeat"], 2)
            self.assertLessEqual(cc1["new_train_repeat"], yolo_snapshot.MAX_NEW_SAMPLE_REPEAT)
            self.assertGreater(cc1["new_train"], 0)
            self.assertEqual(cc1["old_val"], 10)
            self.assertGreater(cc1["new_val"], 0)

            # 零父页泄露验证 + 历史 val 父页的新裁图严格锁在 val 中
            snap1 = run1 / "dataset_snapshot"
            sel_rows = records.read_csv(snap1 / "selection.csv")
            tr_groups = {r["group"] for r in sel_rows if r["split"] == "train"}
            va_groups = {r["group"] for r in sel_rows if r["split"] == "val"}
            self.assertEqual(tr_groups & va_groups, set())
            row_by_name = {r["new_name"]: r for r in sel_rows}
            self.assertEqual(row_by_name[sibling_of_hist_val]["split"], "val")
            self.assertEqual(row_by_name[sibling_of_hist_val]["val_bucket"], "new_val")

            # 固定历史基线全部留在 old_val_list.txt，与 new_val_list.txt 严格互斥
            old_val_stems = {Path(x).stem for x in (snap1 / "old_val_list.txt").read_text(encoding="utf-8").splitlines() if x.strip()}
            new_val_stems = {Path(x).stem for x in (snap1 / "new_val_list.txt").read_text(encoding="utf-8").splitlines() if x.strip()}
            all_val_stems = {Path(x).stem for x in (snap1 / "val_list.txt").read_text(encoding="utf-8").splitlines() if x.strip()}
            self.assertEqual(old_val_stems, set(baseline_vals))
            self.assertEqual(old_val_stems & new_val_stems, set())
            self.assertEqual(old_val_stems | new_val_stems, all_val_stems)

            # train_list.txt 精确反映新样本过采样倍数，老样本 repeat=1
            tr_lines = [Path(x).stem for x in (snap1 / "train_list.txt").read_text(encoding="utf-8").splitlines() if x.strip()]
            tr_counts = Counter(tr_lines)
            for r in sel_rows:
                if r["split"] == "train":
                    self.assertEqual(tr_counts[r["new_name"]], int(r["repeat"]))
                    if r["cohort"] == "new":
                        self.assertEqual(int(r["repeat"]), cc1["new_train_repeat"])
                    else:
                        self.assertEqual(int(r["repeat"]), 1)

            # 学科覆盖验证：分层回放应同时覆盖物理/化学/数学三科
            replayed_subjects = {r["subject_original"] for r in sel_rows if r["split"] == "train" and r["cohort"] == "old"}
            self.assertEqual(replayed_subjects, {"物理", "化学", "数学"})

            # B. 同种子确定性复现
            run2 = train_dir / "m3_replay_auto_repeat"
            run2.mkdir(parents=True)
            train_bridge.create_yolo_workbench_snapshot(
                "m3", run2,
                data_root=data_dir, root_dir=root, train_root=train_dir,
                train_mode="finetune",
                current_weight=cur_pt, pretrained_weight=pre_pt,
                replay_ratio=2.0, replay_min_old=60,
            )
            self.assertEqual(
                (run1 / "dataset_snapshot" / "train_list.txt").read_text(encoding="utf-8"),
                (run2 / "dataset_snapshot" / "train_list.txt").read_text(encoding="utf-8"),
            )

            # C. 校验拦截：篡改 train_list.txt 重复次数必须触发 validate_training_input 报错
            tr_list_path = snap1 / "train_list.txt"
            orig_txt = tr_list_path.read_text(encoding="utf-8")
            tr_list_path.write_text(orig_txt + orig_txt.splitlines()[0] + "\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                yolo_snapshot.validate_training_input("m3", run1, snap1 / "data.yaml", train_root=train_dir)
            tr_list_path.write_text(orig_txt, encoding="utf-8")
            yolo_snapshot.validate_training_input("m3", run1, snap1 / "data.yaml", train_root=train_dir)

    def test_cold_start_fallback_when_current_weight_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            train_dir = root / "train"
            pre_s = root / "models" / "pretrained" / "yolo11s.pt"
            pre_n = root / "models" / "pretrained" / "yolo11n.pt"
            pre_s.parent.mkdir(parents=True)
            pre_s.write_bytes(b"fake-yolo11s")
            pre_n.write_bytes(b"fake-yolo11n")

            for i in range(1, 7):
                _write_reviewed_sample(data_dir, "m4", f"p{i:03d}.填空题区.单题1", [[7, 0.1, 0.3, 0.08, 0.15], [9, 0.5, 0.5, 0.5, 0.2]])
                _write_reviewed_sample(data_dir, "m1", f"p{i:03d}", [[0, 0.2, 0.1, 0.3, 0.08], [4, 0.5, 0.6, 0.8, 0.5]])

            # 1) M4 和 M1 缺失 current.pt 时，默认 finetune 均优雅回退 COCO 预训练底座
            for task, expected_pre in (("m4", pre_s), ("m1", pre_n)):
                run_dir = train_dir / f"{task}_cold_start"
                run_dir.mkdir(parents=True)
                audit = train_bridge.create_yolo_workbench_snapshot(
                    task, run_dir,
                    data_root=data_dir, root_dir=root, train_root=train_dir,
                    train_mode="finetune",
                    current_weight=None, pretrained_weight=expected_pre,
                )
                strat = audit["strategy"]
                self.assertEqual(strat["requested_train_mode"], "finetune")
                self.assertEqual(strat["effective_train_mode"], "coco_retrain")
                self.assertEqual(strat["regime"], "cold_start_coco")
                self.assertTrue(strat["cold_start_fallback"])
                self.assertEqual(strat["fallback_reason"], "missing_current_weight")
                self.assertEqual(Path(strat["initial_model"]), expected_pre)
                # 冷启动回退应使用完整重训超参而非冻结主干
                self.assertEqual(strat["hyperparams"]["freeze"], 0)
                self.assertAlmostEqual(strat["hyperparams"]["lr0"], 2e-4, places=9)
                self.assertGreater(strat["hyperparams"]["scale"], 0.0)
                self.assertGreater(strat["hyperparams"]["translate"], 0.0)
                self.assertGreater(strat["hyperparams"]["degrees"], 0.0)
                self.assertEqual(strat["hyperparams"]["flipud"], 0.0)

            # 2) run_supervised_training 端到端冷启动回退记录进 summary.json 与 list_training_runs
            captured = {}

            def fake_supervise(task, run_dir, cmd, initial, purpose, deploy=False):
                captured["cmd"] = cmd
                captured["initial"] = initial
                return {"success": True, "exit_code": 0}

            with mock.patch.object(train_bridge, "ROOT", root), \
                 mock.patch.object(train_bridge, "DATA", data_dir), \
                 mock.patch.object(train_bridge, "TRAIN", train_dir), \
                 mock.patch.object(train_bridge, "MODELS", root / "models"), \
                 mock.patch("training.yolo_snapshot.ROOT", root), \
                 mock.patch("training.yolo_snapshot.TRAIN", train_dir), \
                 mock.patch.object(box_log, "m_dir", side_effect=lambda m: data_dir / m), \
                 mock.patch.object(train_bridge, "_resolve_task_weights", return_value=(None, pre_s)), \
                 mock.patch.object(train_bridge, "detect_hardware", return_value={"cuda": False, "gpu_name": "", "default_device": "cpu"}), \
                 mock.patch.object(train_bridge, "supervise", side_effect=fake_supervise):
                res = train_bridge.run_supervised_training("m4", run_name="m4_cold_e2e")

            self.assertEqual(Path(captured["initial"]), pre_s)
            self.assertIn("--train-mode", captured["cmd"])
            self.assertEqual(captured["cmd"][captured["cmd"].index("--train-mode") + 1], "finetune")
            self.assertEqual(captured["cmd"][captured["cmd"].index("--model") + 1], str(pre_s))
            self.assertTrue(res["strategy"]["cold_start_fallback"])
            self.assertEqual(res["summary"]["strategy"]["fallback_reason"], "missing_current_weight")

            # 验证 yolo_trainer 子进程重新解析命令时，完整保留冷启动回退与 requested/effective 元数据
            ap = yolo_trainer.build_arg_parser()
            idx_script = captured["cmd"].index("training/yolo_trainer.py")
            trainer_args = ap.parse_args(captured["cmd"][idx_script + 1:])
            resolved_sub = yolo_trainer.resolve_trainer_config(
                trainer_args, train_dir / "m4_cold_e2e",
                current_weight_override=False, pretrained_weight_override=pre_s,
            )
            self.assertEqual(resolved_sub["strategy"]["requested_train_mode"], "finetune")
            self.assertEqual(resolved_sub["strategy"]["effective_train_mode"], "coco_retrain")
            self.assertTrue(resolved_sub["strategy"]["cold_start_fallback"])
            self.assertEqual(resolved_sub["strategy"]["fallback_reason"], "missing_current_weight")
            self.assertEqual(resolved_sub["hyperparams"]["freeze"], 0)
            self.assertGreater(resolved_sub["hyperparams"]["scale"], 0.0)
            self.assertEqual(resolved_sub["hyperparams"]["flipud"], 0.0)

            runs = train_bridge.list_training_runs(root=root)
            m4_run = next(r for r in runs if r["run"] == "m4_cold_e2e")
            self.assertEqual(m4_run["requested_train_mode"], "finetune")
            self.assertEqual(m4_run["train_mode"], "coco_retrain")
            self.assertTrue(m4_run["cold_start_fallback"])
            self.assertEqual(m4_run["fallback_reason"], "missing_current_weight")

            # 3) 当 current.pt 与 COCO 预训练底座同时缺失时，给出明确 FileNotFoundError
            with mock.patch.object(train_bridge, "TRAIN", train_dir), \
                 mock.patch.object(train_bridge, "_resolve_task_weights", return_value=(None, root / "models" / "pretrained" / "missing.pt")):
                with self.assertRaises(FileNotFoundError):
                    train_bridge.run_supervised_training("m4", run_name="m4_both_missing")

    def test_coco_retrain_opt_in_and_paper_safe_geometric_augmentation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cur_pt = root / "models" / "m2" / "m2.pt"
            pre_pt = root / "models" / "pretrained" / "yolo11s.pt"
            cur_pt.parent.mkdir(parents=True)
            pre_pt.parent.mkdir(parents=True)
            cur_pt.write_bytes(b"fake-m2-current")
            pre_pt.write_bytes(b"fake-yolo11s")

            strat = yolo_snapshot.resolve_yolo_strategy(
                "m2",
                train_mode="coco_retrain",
                current_weight=cur_pt,
                pretrained_weight=pre_pt,
                total_reviewed=1500,
                old_train_count=1200,
                new_train_count=80,
            )
            self.assertEqual(strat["requested_train_mode"], "coco_retrain")
            self.assertEqual(strat["effective_train_mode"], "coco_retrain")
            self.assertEqual(strat["regime"], "coco_retrain")
            self.assertFalse(strat["cold_start_fallback"])
            # 必须从 COCO 底座起步，不从 current.pt 起步
            self.assertEqual(Path(strat["initial_model"]), pre_pt)

            hp = strat["hyperparams"]
            self.assertEqual(hp["freeze"], 0)
            self.assertEqual(hp["epochs"], 50)
            self.assertEqual(hp["patience"], 15)
            self.assertAlmostEqual(hp["lr0"], 2e-4, places=9)
            # 解锁温和试卷安全几何增强，但锁定 flipud=0 且 m2 禁用 fliplr
            self.assertAlmostEqual(hp["scale"], 0.15, places=6)
            self.assertAlmostEqual(hp["translate"], 0.05, places=6)
            self.assertAlmostEqual(hp["degrees"], 2.0, places=6)
            self.assertEqual(hp["flipud"], 0.0)
            self.assertEqual(hp["fliplr"], 0.0)
            self.assertEqual(hp["mosaic"], 0.0)

            cmd = train_bridge.build_yolo_train_command(
                "m2", "m2_coco_test", root / "data.yaml", strat,
                batch=4, imgsz=1024, device="0", is_cuda=True, baseline_model=cur_pt,
            )
            self.assertEqual(cmd[cmd.index("--train-mode") + 1], "coco_retrain")
            self.assertEqual(cmd[cmd.index("--model") + 1], str(pre_pt))
            self.assertEqual(cmd[cmd.index("--baseline-model") + 1], str(cur_pt))
            self.assertEqual(cmd[cmd.index("--scale") + 1], "0.15")
            self.assertEqual(cmd[cmd.index("--translate") + 1], "0.05")
            self.assertEqual(cmd[cmd.index("--degrees") + 1], "2.0")
            self.assertEqual(cmd[cmd.index("--flipud") + 1], "0")
            self.assertEqual(cmd[cmd.index("--freeze") + 1], "0")
            self.assertIn("--amp", cmd)

            # 策略推荐助手：小样本时警告慎选 coco_retrain，无权重时推荐首训，有大历史库+新增时推荐回放微调
            rec_small = yolo_snapshot.recommend_training_strategy("m2", reviewed_count=24, current_exists=True, old_count=0, new_count=24)
            self.assertEqual(rec_small["default_mode"], "finetune")
            self.assertEqual(rec_small["recommended_mode"], "finetune")
            self.assertTrue(bool(rec_small["modes"]["coco_retrain"]["warning"]))

            rec_replay = yolo_snapshot.recommend_training_strategy("m3", reviewed_count=2060, current_exists=True, old_count=2040, new_count=20)
            self.assertEqual(rec_replay["recommended_mode"], "finetune")
            self.assertEqual(rec_replay["recommended_regime"], "replay_finetune")
            self.assertEqual(rec_replay["modes"]["coco_retrain"]["warning"], "")

            rec_cold = yolo_snapshot.recommend_training_strategy("m4", reviewed_count=1577, current_exists=False, old_count=0, new_count=1577)
            self.assertEqual(rec_cold["default_mode"], "finetune")
            self.assertEqual(rec_cold["recommended_mode"], "coco_retrain")
            self.assertTrue(rec_cold["modes"]["finetune"]["will_fallback_to_coco"])

    def test_dual_val_snapshot_dataset_loading_and_structured_metrics_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            train_dir = root / "train"
            cur_pt = root / "models" / "m4" / "m4.pt"
            best_pt = train_dir / "m4_dual_run" / "weights" / "best.pt"
            cur_pt.parent.mkdir(parents=True)
            best_pt.parent.mkdir(parents=True)
            cur_pt.write_bytes(b"fake-baseline")
            best_pt.write_bytes(b"fake-candidate")

            # 构造 10 个历史样本（6 train, 4 val）+ 6 个新增样本（显式指定 new_sample_repeat=3）
            splits_rows = []
            for i in range(1, 7):
                stem = f"old_tr_{i:02d}.单题1"
                _write_reviewed_sample(data_dir, "m4", stem, [[7, 0.15, 0.3, 0.1, 0.2], [9, 0.55, 0.5, 0.4, 0.2]])
                splits_rows.append({"new_name": stem, "split": "train", "stage": 0, "group": f"old_tr_{i:02d}", "subject_original": "物理"})
            for i in range(1, 5):
                stem = f"old_va_{i:02d}.单题1"
                _write_reviewed_sample(data_dir, "m4", stem, [[7, 0.15, 0.3, 0.1, 0.2], [9, 0.55, 0.5, 0.4, 0.2]])
                splits_rows.append({"new_name": stem, "split": "val", "stage": 0, "group": f"old_va_{i:02d}", "subject_original": "物理"})
            _write_splits_csv(data_dir, "m4", splits_rows)

            for i in range(1, 7):
                _write_reviewed_sample(data_dir, "m4", f"new_p_{i:02d}.单题1", [[9, 0.5, 0.5, 0.5, 0.25]])

            run_dir = train_dir / "m4_dual_run"
            audit = train_bridge.create_yolo_workbench_snapshot(
                "m4", run_dir,
                data_root=data_dir, root_dir=root, train_root=train_dir,
                train_mode="finetune",
                current_weight=cur_pt,
                new_sample_repeat=3,
            )
            snap = run_dir / "dataset_snapshot"
            self.assertTrue(audit["dual_val"]["has_old_val"])
            self.assertTrue(audit["dual_val"]["has_new_val"])
            self.assertTrue((snap / "old_val.yaml").is_file())
            self.assertTrue((snap / "new_val.yaml").is_file())

            # 真实实例化 SnapshotDataset，验证过采样重复项与独立 old_val/new_val 缓存均无冲突
            cfg = SimpleNamespace(
                imgsz=64, rect=False, cache=None, single_cls=False, task="detect",
                classes=None, fraction=1.0,
                mosaic=0.0, mixup=0.0, cutmix=0.0, copy_paste=0.0, copy_paste_mode="flip",
                degrees=0.0, translate=0.0, scale=0.0, shear=0.0, perspective=0.0,
                flipud=0.0, fliplr=0.0, bgr=0.0, hsv_h=0.0, hsv_s=0.0, hsv_v=0.0,
                erasing=0.0, auto_augment=None, crop_fraction=1.0, mask_ratio=4, overlap_mask=True,
            )
            data_dict = {"names": {0: "sub_no", 1: "blank"}, "channels": 3}
            ds_tr = build_snapshot_dataset(cfg, str(snap / "train_list.txt"), 2, data_dict, mode="train")
            ds_old = build_snapshot_dataset(cfg, str(snap / "old_val_list.txt"), 2, data_dict, mode="val")
            ds_new = build_snapshot_dataset(cfg, str(snap / "new_val_list.txt"), 2, data_dict, mode="val")
            self.assertIsInstance(ds_tr, SnapshotDataset)
            self.assertIsInstance(ds_old, SnapshotDataset)
            self.assertIsInstance(ds_new, SnapshotDataset)
            self.assertEqual(len(ds_tr), audit["effective_train_entries"])
            self.assertEqual(len(ds_old), audit["dual_val"]["old_val_count"])
            self.assertEqual(len(ds_new), audit["dual_val"]["new_val_count"])
            self.assertTrue((snap / "labels" / "old_val_list.cache").is_file())
            self.assertTrue((snap / "labels" / "new_val_list.cache").is_file())

            # Mock 评估钩子：情况 A（老卷稳定 +0.4%，新卷大涨 +6.5%）
            def fake_eval_healthy(weight_path, yaml_path):
                wname = Path(weight_path).name
                yname = Path(yaml_path).name
                table = {
                    ("best.pt", "data.yaml"): {"metrics/mAP50(B)": 0.918, "metrics/mAP50-95(B)": 0.742, "metrics/precision(B)": 0.93, "metrics/recall(B)": 0.90, "fitness": 0.76},
                    ("best.pt", "old_val.yaml"): {"metrics/mAP50(B)": 0.924, "metrics/mAP50-95(B)": 0.755, "metrics/precision(B)": 0.94, "metrics/recall(B)": 0.91, "fitness": 0.77},
                    ("best.pt", "new_val.yaml"): {"metrics/mAP50(B)": 0.895, "metrics/mAP50-95(B)": 0.710, "metrics/precision(B)": 0.91, "metrics/recall(B)": 0.88, "fitness": 0.73},
                    ("m4.pt", "data.yaml"): {"metrics/mAP50(B)": 0.885, "metrics/mAP50-95(B)": 0.710, "metrics/precision(B)": 0.90, "metrics/recall(B)": 0.87, "fitness": 0.73},
                    ("m4.pt", "old_val.yaml"): {"metrics/mAP50(B)": 0.920, "metrics/mAP50-95(B)": 0.750, "metrics/precision(B)": 0.93, "metrics/recall(B)": 0.90, "fitness": 0.765},
                    ("m4.pt", "new_val.yaml"): {"metrics/mAP50(B)": 0.830, "metrics/mAP50-95(B)": 0.650, "metrics/precision(B)": 0.85, "metrics/recall(B)": 0.81, "fitness": 0.668},
                }
                return records.normalize_val_metrics(table[(wname, yname)])

            dv = yolo_trainer.evaluate_dual_validation(
                run_dir, best_pt, baseline_weight=cur_pt, task="m4", evaluator=fake_eval_healthy,
            )
            self.assertFalse(dv["forgetting_alert"])
            self.assertAlmostEqual(dv["old_val"]["mAP50"], 0.924, places=4)
            self.assertEqual(dv["baseline_val"], dv["old_val"])
            self.assertAlmostEqual(dv["new_val"]["mAP50"], 0.895, places=4)
            self.assertAlmostEqual(dv["deltas"]["old_val"]["mAP50"], 0.004, places=4)
            self.assertAlmostEqual(dv["deltas"]["new_val"]["mAP50"], 0.065, places=4)
            self.assertIn("老卷稳定", dv["verdict"])
            self.assertIn("新卷提升", dv["verdict"])

            # summary.json 持久化与 list_training_runs 读回
            summary_disk = records.read_run_summary(run_dir)
            self.assertEqual(summary_disk["dual_val"]["deltas"]["new_val"]["mAP50"], 0.065)
            listed = train_bridge.list_training_runs(root=root)
            self.assertEqual(listed[0]["run"], "m4_dual_run")
            self.assertEqual(listed[0]["dual_val"]["deltas"]["old_val"]["mAP50"], 0.004)

            # 情况 B（灾难性遗忘告警：老卷掉点 -3.5%）
            def fake_eval_regressed(weight_path, yaml_path):
                res = fake_eval_healthy(weight_path, yaml_path)
                if Path(weight_path).name == "best.pt" and Path(yaml_path).name == "old_val.yaml":
                    res = dict(res, mAP50=0.885)
                return res

            dv_bad = yolo_trainer.evaluate_dual_validation(
                run_dir, best_pt, baseline_weight=cur_pt, task="m4", evaluator=fake_eval_regressed,
            )
            self.assertTrue(dv_bad["forgetting_alert"])
            self.assertAlmostEqual(dv_bad["deltas"]["old_val"]["mAP50"], -0.035, places=4)
            self.assertIn("警惕老卷回退", dv_bad["verdict"])

    def test_workbench_http_routes_state_and_cli_plumbing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            batches = root / "batches"
            data_dir = root / "data"
            (root / "models" / "m3").mkdir(parents=True)
            (root / "models" / "pretrained").mkdir(parents=True)
            (root / "models" / "m3" / "m3.pt").write_bytes(b"fake-m3-cur")
            (root / "models" / "pretrained" / "yolo11s.pt").write_bytes(b"fake-yolo11s")
            (root / "models" / "pretrained" / "yolo11n.pt").write_bytes(b"fake-yolo11n")
            for i in range(1, 9):
                _write_reviewed_sample(data_dir, "m3", f"p{i:02d}.填空题区", [[5, 0.5, 0.5, 0.6, 0.4]])

            state = wb_serve.WorkbenchState(root=root, batches_root=batches, port=0)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), wb_serve.make_handler(state))
            port = srv.server_address[1]
            state.port = port
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            base = f"http://127.0.0.1:{port}"

            def req_json(method: str, path: str, body: dict | None = None):
                raw = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(
                    base + path,
                    data=raw,
                    headers={"Content-Type": "application/json"},
                    method=method,
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status, json.loads(r.read().decode("utf-8"))
                except urllib.error.HTTPError as he:
                    return he.code, json.loads(he.read().decode("utf-8"))

            try:
                # 1) GET /api/train/overview 返回双模元数据与每模块 strategy_recommendation
                with mock.patch.object(train_bridge, "detect_hardware", return_value={"cuda": False, "gpu_name": "", "default_device": "cpu"}):
                    code_ov, ov = req_json("GET", "/api/train/overview")
                self.assertEqual(code_ov, 200)
                self.assertTrue(ov["ok"])
                self.assertEqual([m["id"] for m in ov["train_modes"]], ["finetune", "coco_retrain"])
                m3_mod = next(m for m in ov["modules"] if m["task"] == "m3")
                self.assertEqual(m3_mod["strategy_recommendation"]["default_mode"], "finetune")
                self.assertIn("coco_retrain", m3_mod["strategy_recommendation"]["modes"])
                self.assertTrue(m3_mod["pretrained_exists"])
                m4_mod = next(m for m in ov["modules"] if m["task"] == "m4")
                self.assertTrue(m4_mod["strategy_recommendation"]["modes"]["finetune"]["will_fallback_to_coco"])

                # 2) POST /api/train/strategy-preview：默认 finetune vs 显式 coco_retrain vs 非法参数拦截
                with mock.patch.object(train_bridge, "detect_hardware", return_value={"cuda": False, "gpu_name": "", "default_device": "cpu"}):
                    code_ft, prev_ft = req_json("POST", "/api/train/strategy-preview", {"task": "m3"})
                    code_co, prev_co = req_json("POST", "/api/train/strategy-preview", {"task": "m3", "train_mode": "coco_retrain"})
                    code_bad_mode, _ = req_json("POST", "/api/train/strategy-preview", {"task": "m3", "train_mode": "invalid_mode"})
                    code_bad_flip, _ = req_json("POST", "/api/train/strategy-preview", {"task": "m3", "flipud": 0.5})
                    code_bad_cnn, _ = req_json("POST", "/api/train/strategy-preview", {"task": "choice", "train_mode": "coco_retrain"})

                self.assertEqual(code_ft, 200)
                self.assertEqual(prev_ft["strategy"]["effective_train_mode"], "finetune")
                self.assertEqual(prev_ft["strategy"]["regime"], "small_data_finetune")
                self.assertEqual(prev_ft["strategy"]["hyperparams"]["freeze"], 10)
                self.assertAlmostEqual(prev_ft["strategy"]["hyperparams"]["lr0"], 5e-5, places=9)

                self.assertEqual(code_co, 200)
                self.assertEqual(prev_co["strategy"]["effective_train_mode"], "coco_retrain")
                self.assertEqual(prev_co["strategy"]["hyperparams"]["freeze"], 0)
                self.assertGreater(prev_co["strategy"]["hyperparams"]["scale"], 0.0)
                self.assertEqual(prev_co["strategy"]["hyperparams"]["flipud"], 0.0)

                self.assertEqual(code_bad_mode, 400)
                self.assertEqual(code_bad_flip, 400)
                self.assertEqual(code_bad_cnn, 400)

                # 3) POST /api/train/start 透传策略参数到 train_bridge.py（mock Popen 不起真实训练）
                spawned_cmds = []

                class FakeProc:
                    def __init__(self, cmd, **kwargs):
                        spawned_cmds.append(cmd)
                        self.stdout = io.StringIO("mock train done\n")
                        self.pid = 99999

                    def poll(self):
                        return 0

                    def wait(self, timeout=None):
                        return 0

                with mock.patch.object(train_bridge, "detect_hardware", return_value={"cuda": False, "gpu_name": "", "default_device": "cpu"}), \
                     mock.patch("apps.workbench.state_train_ai.subprocess.Popen", side_effect=FakeProc):
                    code_st, res_st = req_json("POST", "/api/train/start", {
                        "task": "m3",
                        "train_mode": "coco_retrain",
                        "scale": 0.2,
                        "degrees": 3.0,
                        "replay_enabled": False,
                        "new_sample_repeat": 2,
                    })
                    self.assertEqual(code_st, 200)
                    self.assertTrue(res_st["ok"])
                    self.assertEqual(res_st["train_mode"], "coco_retrain")
                    self.assertEqual(res_st["effective_train_mode"], "coco_retrain")
                    # 等后台模拟线程快速收尾
                    for _ in range(50):
                        if not state.train_job_snapshot().get("running"):
                            break
                        threading.Event().wait(0.05)

                self.assertEqual(len(spawned_cmds), 1)
                cmd = spawned_cmds[0]
                self.assertIn("--train-mode", cmd)
                self.assertEqual(cmd[cmd.index("--train-mode") + 1], "coco_retrain")
                self.assertEqual(cmd[cmd.index("--scale") + 1], "0.2")
                self.assertEqual(cmd[cmd.index("--degrees") + 1], "3.0")
                self.assertIn("--no-replay", cmd)
                self.assertEqual(cmd[cmd.index("--new-sample-repeat") + 1], "2")
                # 未显式传 --epochs / --lr 时，不覆盖策略默认值
                self.assertNotIn("--epochs", cmd)
                self.assertNotIn("--lr", cmd)
            finally:
                srv.shutdown()
                srv.server_close()

            # 4) CLI `train plan` / `train start` 参数解析校验
            with mock.patch.object(
                sys, "argv",
                ["workbench", "train", "plan", "--task", "m4", "--train-mode", "coco_retrain", "--degrees", "2.5", "--json"],
            ), mock.patch.object(wb_cli, "cmd_train", return_value=0) as m_cmd:
                rc = wb_cli.main()
            self.assertEqual(rc, 0)
            parsed_cli = m_cmd.call_args[0][0]
            self.assertEqual(parsed_cli.action, "plan")
            self.assertEqual(parsed_cli.task, "m4")
            self.assertEqual(parsed_cli.train_mode, "coco_retrain")
            self.assertEqual(parsed_cli.degrees, 2.5)


if __name__ == "__main__":
    unittest.main()
