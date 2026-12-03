# -*- coding: utf-8 -*-
"""Tests for Workbench Step 3 routing state machine, HTTP API, SSE projection, AI auto-plan, and CLI."""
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

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.workbench import cli as wb_cli, core as wb_core, server as wb_serve  # noqa: E402


def _http_json(url: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=8) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _seed_batch(batches_root: Path, batch_id: str = "20261201_phys"):
    bdir = batches_root / batch_id
    rec_dir = bdir / "recognized"
    (rec_dir / "images").mkdir(parents=True)
    (rec_dir / "pages").mkdir(parents=True)
    (bdir / "images").mkdir(parents=True)

    pages = []
    for idx in range(1, 4):
        pid = f"p{idx - 1:03d}"
        im = Image.new("RGB", (1000, 1400), (255, 255, 255))
        draw = ImageDraw.Draw(im)
        draw.rectangle([100, 100, 900, 360], outline=(40, 40, 40), width=3)
        draw.rectangle([100, 420, 900, 760], outline=(40, 40, 40), width=3)
        draw.rectangle([100, 820, 900, 1300], outline=(40, 40, 40), width=3)
        im.save(rec_dir / "images" / f"{pid}.jpg", format="JPEG")

        # z1 (top fill zone): neat YOLO box [120,450,860,720]
        # z2 (bottom fill zone): bad YOLO box [120,860,500,1000]
        boxes = [
            {"cls": 1, "box": [100, 100, 900, 360], "source": "yolo", "verified": False},
            {"cls": 4, "box": [100, 420, 900, 760], "source": "yolo", "verified": False},
            {"cls": 4, "box": [100, 820, 900, 1300], "source": "yolo", "verified": False},
            {"cls": 5, "box": [120, 450, 860, 720], "source": "yolo", "verified": False, "tag": "z1_orig_yolo"},
            {"cls": 5, "box": [120, 860, 500, 1000], "source": "yolo", "verified": False, "tag": "z2_bad_yolo"},
        ]
        page = {
            "id": pid, "name": f"exam_{idx:03d}", "image": f"images/{pid}.jpg",
            "width": 1000, "height": 1400, "boxes": boxes,
            "items": [
                {"id": f"{pid}_c0", "page_id": pid, "kind": "choice", "box": [120, 140, 260, 200], "answer": "A"},
                {"id": f"{pid}_f1", "page_id": pid, "kind": "fill", "box": [120, 450, 860, 720], "status": "待可选识字"},
                {"id": f"{pid}_f2_stale", "page_id": pid, "kind": "fill", "box": [120, 860, 500, 1000], "status": "待可选识字"},
            ],
            "status": "本地检测完成",
        }
        pages.append(page)
        (rec_dir / "pages" / f"{pid}.json").write_text(json.dumps(page, ensure_ascii=False), encoding="utf-8")

    (rec_dir / "results.json").write_text(json.dumps({
        "status": "本地检测完成（未调用视觉识字）",
        "pages": pages,
        "grids": [],
        "stats": {"pages": 3, "pages_total": 3, "page_failures": 0, "detect_only": True},
    }, ensure_ascii=False), encoding="utf-8")

    meta = {
        "batch_id": batch_id,
        "subject": "物理",
        "created_at": "2026-12-01 20:00:00",
        "total_images": 3,
        "images_dir": str(bdir / "images"),
        "recognize_dir": str(rec_dir),
    }
    (bdir / "batch.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    wb_core.set_active_batch(batch_id, batches_root)
    return rec_dir


class TestRoutingPlanAndDistillation(unittest.TestCase):
    def test_auto_plan_sse_and_incremental_patch_preserves_unselected_yolo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            batches = root / "batches"
            rec_dir = _seed_batch(batches)
            state = wb_serve.WorkbenchState(root=root, batches_root=batches, port=0)

            events_seen = []
            q = state.bus.subscribe()

            # 1) Initial plan defaults to 100% local YOLO (0 API calls)
            res0 = state.routing_get_plan(auto_cluster=True)
            self.assertTrue(res0["ok"])
            plan0 = res0["plan"]
            self.assertEqual(len(plan0["clusters"]), 1)
            self.assertEqual(plan0["estimate"]["m3_api_calls"], 0)

            # 2) Method 3: AI auto-plan recommends z1=yolo, z2=vlm_api (with optional m4=vlm_api)
            def fake_auto_plan_tx(cfg, sp, up, raw):
                return {
                    "ms": 20.0,
                    "usage": {"prompt_tokens": 800, "completion_tokens": 70},
                    "content": json.dumps({
                        "slots": [
                            {"slot_id": "z1", "m3_engine": "yolo", "m4_engine": "skip", "confidence": 0.96, "reason": "本地切题准确"},
                            {"slot_id": "z2", "m3_engine": "vlm_api", "m4_engine": "vlm_api", "confidence": 0.94, "reason": "实验图被截断"},
                        ]
                    }, ensure_ascii=False),
                }

            ap_res = state.routing_auto_plan({}, transport=fake_auto_plan_tx, sync=True, pace_seconds=0.0)
            self.assertTrue(ap_res["ok"])
            self.assertEqual(ap_res["api_recommended"], 1)
            slots = ap_res["plan"]["clusters"][0]["slots"]
            self.assertEqual(slots[0]["m3_engine"], "yolo")
            self.assertEqual(slots[1]["m3_engine"], "vlm_api")
            self.assertEqual(slots[1]["m4_engine"], "vlm_api")
            self.assertEqual(slots[1]["ai_reason"], "实验图被截断")
            self.assertEqual(ap_res["plan"]["estimate"]["m3_api_calls"], 3)

            # Verify SSE events were emitted for GUI live highlight projection
            while not q.empty():
                events_seen.append(q.get_nowait())
            actions = [e.get("action") for e in events_seen if e.get("step") == "routing_plan"]
            self.assertIn("view", actions)
            self.assertIn("select", actions)
            self.assertIn("auto_plan_done", actions)

            # 3) Switch 1 execute: incremental patch ONLY touches z2, leaves z1 YOLO box intact!
            call_tasks = []

            def fake_box_tx(cfg, sp, up, raw):
                if "sub_no" in sp:
                    call_tasks.append("m4")
                    return {
                        "ms": 12.0,
                        "usage": {"prompt_tokens": 600, "completion_tokens": 60},
                        "content": json.dumps({"sub_no": [[20, 40, 90, 180]], "blank": [[120, 40, 500, 200]]}),
                    }
                call_tasks.append("m3")
                return {
                    "ms": 18.0,
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 90},
                    "content": json.dumps({
                        "blocks": [
                            {"q": "22", "box": [20, 40, 960, 460], "num_box": [20, 40, 90, 120]},
                            {"q": "23", "box": [20, 500, 960, 950], "num_box": [20, 500, 90, 580]},
                        ]
                    }),
                }

            ex_res = state.routing_execute({"concurrency": 2}, transport=fake_box_tx, sync=True)
            self.assertTrue(ex_res["ok"])
            # 3 pages × 1 M3 zone = 3 M3 calls; 3 pages × 2 new M3 blocks = 6 M4 calls
            self.assertEqual(call_tasks.count("m3"), 3)
            self.assertEqual(call_tasks.count("m4"), 6)

            updated = json.loads((rec_dir / "results.json").read_text(encoding="utf-8"))
            p0_boxes = updated["pages"][0]["boxes"]
            # z1 original YOLO box MUST be untouched!
            z1_orig = [b for b in p0_boxes if b.get("tag") == "z1_orig_yolo"]
            self.assertEqual(len(z1_orig), 1)
            self.assertEqual(z1_orig[0]["source"], "yolo")
            # z2 old bad YOLO box MUST be removed and replaced by 2 VLM M3 blocks + 2 M3 nums + M4 fine boxes
            z2_bad = [b for b in p0_boxes if b.get("tag") == "z2_bad_yolo"]
            self.assertEqual(len(z2_bad), 0)
            vlm_m3 = [b for b in p0_boxes if b["cls"] == 5 and b.get("source") == "vlm_api"]
            vlm_m4 = [b for b in p0_boxes if b["cls"] in (7, 9) and b.get("source") == "vlm_api"]
            self.assertEqual(len(vlm_m3), 2)
            self.assertTrue(all(b.get("stage") == "m3" for b in vlm_m3))
            self.assertTrue(all(b.get("verified") is False for b in vlm_m3 + vlm_m4))
            self.assertEqual(len(vlm_m4), 4)  # 2 blocks × (1 sub_no + 1 blank)
            # Stale z2 YOLO fill item MUST be purged while choice & z1 fill items remain intact
            p0_items = updated["pages"][0]["items"]
            item_ids = {it["id"] for it in p0_items}
            self.assertIn("p000_c0", item_ids)
            self.assertIn("p000_f1", item_ids)
            self.assertNotIn("p000_f2_stale", item_ids)
            self.assertEqual(sum(1 for it in p0_items if it["kind"] == "fill"), 3)  # 1 z1 + 2 new z2 API blocks

    def test_routing_http_endpoints_and_cli_isomorphism(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            batches = root / "batches"
            _seed_batch(batches)
            state = wb_serve.WorkbenchState(root=root, batches_root=batches, port=0)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), wb_serve.make_handler(state))
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                st, r_plan = _http_json(f"{base}/api/routing/plan")
                self.assertEqual(st, 200)
                self.assertTrue(r_plan["ok"])
                self.assertEqual(r_plan["page"]["page_id"], "p000")

                # Page image endpoint serves valid JPEG
                with urllib.request.urlopen(f"{base}{r_plan['page']['image_url']}", timeout=5) as img_resp:
                    self.assertEqual(img_resp.status, 200)
                    self.assertIn("image/jpeg", img_resp.headers.get("Content-Type", ""))

                # CLI routing select drives the exact same Hub endpoint!
                with mock.patch.object(
                    sys, "argv",
                    ["workbench", "routing", "select", "--cluster", "c1", "--slot", "z2", "--m3", "vlm_api", "--reason", "CLI测试选区", "--hub", base, "--json", "--quiet"],
                ):
                    rc = wb_cli.main()
                self.assertEqual(rc, 0)

                st2, r_plan2 = _http_json(f"{base}/api/routing/plan")
                self.assertEqual(st2, 200)
                z2 = next(s for s in r_plan2["plan"]["clusters"][0]["slots"] if s["slot_id"] == "z2")
                self.assertEqual(z2["m3_engine"], "vlm_api")
                self.assertEqual(z2["ai_reason"], "CLI测试选区")
            finally:
                state._stop_event.set()
                srv.shutdown()
                srv.server_close()

    def test_filter_unmatched_m3_reversible_and_safe(self):
        from engine.recognizer_core import apply_unmatched_m3_filter_page

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            batches = root / "batches"
            rec_dir = _seed_batch(batches)
            # 在 p000 的 z1 区域塞入：1 个已配题号的真实框 + 1 个重叠无题号右半杂框 + 1 个人工画框
            res_path = rec_dir / "results.json"
            res = json.loads(res_path.read_text(encoding="utf-8"))
            p0 = res["pages"][0]
            p0["boxes"].extend([
                {"cls": 6, "box": [112, 455, 138, 482], "stage": "m3", "source": "yolo", "verified": False},
                {"cls": 5, "box": [260, 445, 895, 515], "stage": "m3", "source": "yolo", "verified": False},  # 无题号杂框
                {"cls": 5, "box": [120, 560, 500, 620], "stage": "m3", "source": "yolo", "manual": True, "verified": False},  # 人工框绝不过滤
            ])
            p0["items"].append(
                {"id": "p000_ghost", "page_id": "p000", "kind": "fill", "box": [260, 445, 895, 515], "number": None, "issues": ["大题未配到题号框"], "status": "待可选识字"}
            )
            res_path.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")

            # 单元测试单页过滤与安全守卫
            pg_copy = json.loads(json.dumps(p0))
            r_on = apply_unmatched_m3_filter_page(pg_copy, True)
            self.assertTrue(r_on["changed"])
            self.assertEqual(r_on["filtered_boxes"], 2)  # p000 z2 旧无题号框 + z1 重叠右半杂框
            self.assertTrue(any(b.get("manual") for b in pg_copy["boxes"]))  # 人工框安全保留
            self.assertNotIn("p000_ghost", {it["id"] for it in pg_copy["items"]})

            # 关闭开关：无损还原
            r_off = apply_unmatched_m3_filter_page(pg_copy, False)
            self.assertTrue(r_off["changed"])
            self.assertEqual(r_off["restored_boxes"], 2)
            self.assertIn("p000_ghost", {it["id"] for it in pg_copy["items"]})

            # 集成测试：通过 state.routing_set_switches 切换，同时持久化 infer_settings 并刷新聚类均值
            state = wb_serve.WorkbenchState(root=root, batches_root=batches, port=0)
            state.routing_cluster(batch_id="20261201_phys", preserve_existing=False, source="system")
            sw_on = state.routing_set_switches({"batch_id": "20261201_phys", "filter_unmatched_m3": True}, source="gui")
            self.assertTrue(sw_on["ok"])
            self.assertTrue(sw_on["plan"]["switches"]["filter_unmatched_m3"])
            self.assertGreater(sw_on["filter_result"]["filtered_boxes"], 0)
            self.assertTrue(wb_core.get_infer_settings(batches)["filter_unmatched_m3"])

            # 若随后用 API 替换了 z2，再关闭过滤开关时绝不会把 z2 的旧 YOLO 杂框还原回来
            state.routing_select_slot({"batch_id": "20261201_phys", "cluster_id": "c1", "slot_id": "z2", "m3_engine": "vlm_api"}, source="gui")
            def _mock_m3(cfg, sp, up, raw):
                return {"ms": 5.0, "usage": {}, "content": json.dumps({"blocks": [{"q": "20", "box": [50, 50, 950, 450]}]})}
            state.routing_execute({"batch_id": "20261201_phys", "m3_mode": "block_only"}, transport=_mock_m3, sync=True)

            sw_off = state.routing_set_switches({"batch_id": "20261201_phys", "filter_unmatched_m3": False}, source="gui")
            self.assertTrue(sw_off["ok"])
            self.assertFalse(sw_off["plan"]["switches"]["filter_unmatched_m3"])
            updated_after = json.loads(res_path.read_text(encoding="utf-8"))
            z2_m3 = [b for b in updated_after["pages"][0]["boxes"] if b["cls"] == 5 and b["box"][1] >= 800]
            self.assertEqual(len(z2_m3), 1)
            self.assertEqual(z2_m3[0]["source"], "vlm_api")

    def test_tree_probe_non_destructive_cache_reuse_and_selective_cls5_anchor(self):
        from training import ref_examples, vlm_box_infer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            batches = root / "batches"
            rec_dir = _seed_batch(batches, "20261203_tree")
            # 给每页的 z2 加入本地精准大题号 cls=6（tag=keep_local_qno），制造未配对大题号缺陷
            res_path = rec_dir / "results.json"
            res = json.loads(res_path.read_text(encoding="utf-8"))
            for pg in res["pages"]:
                pg["boxes"].append({"cls": 6, "box": [118, 865, 152, 900], "stage": "m3", "source": "yolo", "verified": False, "tag": "keep_local_qno"})
                pg["boxes"].append({"cls": 6, "box": [118, 1080, 152, 1115], "stage": "m3", "source": "yolo", "verified": False, "tag": "keep_local_qno"})
                (rec_dir / "pages" / f"{pg['id']}.json").write_text(json.dumps(pg, ensure_ascii=False), encoding="utf-8")
            res_path.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")

            # 保存 1 张 M3 自定义参考图验证 Few-Shot 多图通道
            ref_im = Image.new("RGB", (600, 400), (250, 250, 250))
            import io
            buf = io.BytesIO()
            ref_im.save(buf, format="JPEG")
            saved_ref = ref_examples.save_custom_ref_image(
                "m3", buf.getvalue(), label="物理参考图", boxes=[[5, 0.5, 0.3, 0.8, 0.4], [6, 0.12, 0.16, 0.06, 0.08]], root=root,
            )
            self.assertTrue(saved_ref["ok"])

            state = wb_serve.WorkbenchState(root=root, batches_root=batches, port=0)
            state.routing_get_plan(auto_cluster=True)

            # 1) 配置横向状态树：仅 M3 勾选 5(大题框)，scope=selected(z2)，带参考图 + 大题号锚点
            tr_res = state.routing_update_tree({
                "cluster_id": "c1",
                "action": "update",
                "input_mode": "with_ref",
                "use_grid": True,
                "use_yolo_qno_anchor": True,
                "ref_images": {"m3": [saved_ref["id"]]},
                "tree": {
                    "m3": {"engine": "vlm_api", "classes": [5], "scope": "selected", "slot_ids": ["z2"]},
                },
            })
            self.assertTrue(tr_res["ok"])
            self.assertIn("大题框", tr_res["plan"]["clusters"][0]["distill_summary"])

            # 2) 单图探测 p000：验证收到 Few-Shot 参考图 + 注入本地大题号锚点，且绝不污染 results.json！
            seen_prompts = []
            seen_few_shots = []
            call_count = [0]

            def fake_tx(cfg, sp, up, raw, few_shot_examples=None):
                call_count[0] += 1
                seen_prompts.append(up)
                seen_few_shots.append(len(few_shot_examples or []))
                return {
                    "ms": 25.0,
                    "usage": {"prompt_tokens": 1100, "completion_tokens": 90},
                    "content": json.dumps({
                        "blocks": [
                            {"q": "20", "box": [20, 80, 960, 480]},
                            {"q": "21", "box": [20, 520, 960, 940]},
                        ]
                    }),
                }

            orig_results_txt = res_path.read_text(encoding="utf-8")
            pr = state.routing_probe({"cluster_id": "c1", "page_id": "p000"}, transport=fake_tx)
            self.assertTrue(pr["ok"], pr)
            self.assertEqual(call_count[0], 1)
            self.assertEqual(seen_few_shots[0], 1)
            self.assertIn("本地高置信大题号锚点", seen_prompts[0])
            # 单图探测绝不覆盖 results.json！
            self.assertEqual(res_path.read_text(encoding="utf-8"), orig_results_txt)
            # 探测后 p000 的 M3 配对从 1 提升到 2！
            self.assertEqual(pr["probe"]["after_health"]["fill_slot_health"]["z2"]["paired"], 2)

            # 3) 批量应用到版面（3 页）：p000 命中探测缓存零重复扣费，仅实际调用 p001 / p002 共 2 次！
            ex = state.routing_execute({"cluster_id": "c1", "scope": "cluster", "concurrency": 1}, transport=fake_tx, sync=True)
            self.assertTrue(ex["ok"], ex)
            self.assertEqual(ex["execution"]["reused_probe_pages"], 1)
            self.assertEqual(call_count[0], 3)  # 1 (probe) + 2 (p001, p002) = 3，绝不重复扣 p000！

            # 4) 验证细粒度原位替换：仅 cls=5 被替换为 vlm_api，原有本地精准 cls=6 (keep_local_qno) 100% 完好保留！
            updated = json.loads(res_path.read_text(encoding="utf-8"))
            p0_boxes = updated["pages"][0]["boxes"]
            kept_qnos = [b for b in p0_boxes if b.get("tag") == "keep_local_qno"]
            self.assertEqual(len(kept_qnos), 2)
            self.assertTrue(all(b["source"] == "yolo" for b in kept_qnos))
            z2_api_bigs = [b for b in p0_boxes if b["cls"] == 5 and b.get("source") == "vlm_api" and b["box"][1] >= 800]
            self.assertEqual(len(z2_api_bigs), 2)

            # 5) 验证 M1 / M2 细粒度 VLM 原语与 Few-Shot 消息组装
            im_test = Image.new("RGB", (800, 600), (255, 255, 255))
            r_m1 = vlm_box_infer.infer_m1_vlm_on_image(
                im_test, target_classes=[4],
                transport=lambda c, s, u, r: {"ms": 5, "usage": {}, "content": json.dumps({"identity": [[10, 10, 100, 100]], "fill_zone": [[100, 200, 900, 900]]})},
            )
            self.assertEqual([b["cls"] for b in r_m1["pixel_boxes"]], [4])
            r_m2 = vlm_box_infer.infer_m2_vlm_on_image(
                im_test, target_classes=[3],
                transport=lambda c, s, u, r: {"ms": 5, "usage": {}, "content": json.dumps({"q_num": [[10, 20, 80, 90]], "option": [[100, 20, 450, 90]]})},
            )
            self.assertEqual([b["cls"] for b in r_m2["pixel_boxes"]], [3])
            msgs = vlm_box_infer.build_vlm_messages("sys", "usr", b"img", few_shot_examples=[{"image_bytes": b"ref", "assistant_json": "{}"}])
            self.assertEqual([m["role"] for m in msgs], ["system", "user", "assistant", "user"])

            # 6) 存为全局默认写回隔离根目录 config.json
            sd = state.routing_update_tree({"cluster_id": "c1", "action": "save_default", "max_cost_cny": 6.5})
            self.assertTrue(sd["ok"])
            self.assertTrue((root / "config.json").is_file())
            disk_cfg = json.loads((root / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(disk_cfg["distill"]["default_input_mode"], "with_ref")
            self.assertAlmostEqual(disk_cfg["distill"]["max_cost_cny"], 6.5)

    def test_streaming_auto_plan_tok_per_sec_and_per_page_atomic_flush(self):
        """验证 AI 自动配置真流式 tok/s SSE 与蒸馏执行逐页原子落盘 results.json（不等全部完成才刷新）。"""
        from training import vlm_box_infer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            batches = root / "batches"
            rec_dir = _seed_batch(batches, "20261203_stream")
            state = wb_serve.WorkbenchState(root=root, batches_root=batches, port=0)
            state.routing_get_plan(auto_cluster=True)

            # 1) 验证 _stream_vlm_transport 真流式解析与 tok/s 回调
            deltas_seen = []
            fake_chunks = [
                {"choices": [{"delta": {"content": '{"slots":[{"slot_id":"z1","m3_engine":"yolo","reason":"完整"},'}}]},
                {"choices": [{"delta": {"content": '{"slot_id":"z2","m3_engine":"vlm_api","m3_classes":[5],"reason":"缺框"}]}'}}]},
                {"choices": [], "usage": {"prompt_tokens": 500, "completion_tokens": 42}},
            ]
            cfg_mock = {"provider": "mock", "model": "mock-vlm", "endpoint": "http://mock", "api_key": "mock"}
            stream_res = vlm_box_infer._stream_vlm_transport(
                cfg_mock, "sys", "usr", b"img",
                on_delta=lambda d: deltas_seen.append(d),
                stream_iter=lambda payload: iter(fake_chunks),
            )
            self.assertEqual(stream_res["tokens"], 42)
            self.assertGreater(stream_res["tok_per_sec"], 0.0)
            self.assertTrue(any(d.get("stage") == "streaming" and d.get("tok_per_sec", 0) > 0 for d in deltas_seen))

            # 2) 验证 routing_auto_plan 透传 on_delta 发射 auto_plan_stream SSE
            q = state.bus.subscribe()

            def fake_stream_auto_tx(cfg, sp, up, raw, on_delta=None):
                if on_delta:
                    on_delta({"stage": "streaming", "tokens": 20, "tok_per_sec": 48.5, "elapsed_s": 0.4})
                return stream_res

            ap = state.routing_auto_plan({}, transport=fake_stream_auto_tx, sync=True, pace_seconds=0.0)
            self.assertTrue(ap["ok"])
            self.assertEqual(ap["api_recommended"], 1)

            stream_evts = []
            while not q.empty():
                stream_evts.append(q.get_nowait())
            ap_streams = [e for e in stream_evts if e.get("step") == "routing_plan" and e.get("action") == "auto_plan_stream"]
            self.assertTrue(len(ap_streams) >= 1)
            self.assertAlmostEqual(ap_streams[0]["tok_per_sec"], 48.5, places=1)

            # 3) 验证 routing_execute 逐页原子落盘 results.json（第 1 页刚完，磁盘即可读到第 1 页新框！）
            res_path = rec_dir / "results.json"
            mid_disk_saw_p0_vlm = []
            call_seq = [0]

            def fake_incremental_box_tx(cfg, sp, up, raw):
                call_seq[0] += 1
                if call_seq[0] == 2:
                    # 第 2 页调用开始时，第 1 页必须已经原子落盘到 results.json！
                    disk_mid = json.loads(res_path.read_text(encoding="utf-8"))
                    p0_vlm = [b for b in disk_mid["pages"][0]["boxes"] if b.get("source") == "vlm_api"]
                    mid_disk_saw_p0_vlm.append(len(p0_vlm))
                return {
                    "ms": 10.0,
                    "usage": {"prompt_tokens": 500, "completion_tokens": 50},
                    "content": json.dumps({"blocks": [{"q": "20", "box": [20, 50, 960, 480]}]}),
                }

            ex = state.routing_execute({"concurrency": 1}, transport=fake_incremental_box_tx, sync=True)
            self.assertTrue(ex["ok"])
            self.assertEqual(mid_disk_saw_p0_vlm, [1], "第 1 页蒸馏完成后必须立刻原子落盘到 results.json")

            exec_evts = []
            while not q.empty():
                exec_evts.append(q.get_nowait())
            prog_evts = [e for e in exec_evts if e.get("step") == "routing_plan" and e.get("action") == "execute_progress"]
            self.assertEqual(len(prog_evts), 3)
            self.assertEqual([e.get("page_id") for e in prog_evts], ["p000", "p001", "p002"])
            self.assertTrue(all(e.get("page_ok") is True and e.get("flushed") is True for e in prog_evts))


if __name__ == "__main__":
    unittest.main()
