# -*- coding: utf-8 -*-
"""20261202-5 专项回归测试：启动器载入动画与并行启动、双端顶栏胶囊锁死、8904 零卡顿调框、工作台双方案切场持久化。"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from apps.workbench import server as wb_server
from engine import app_config

ROOT = Path(__file__).resolve().parents[1]


class TestModeTransitionConfigAndRoutes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name)
        self.batches_root = self.work / "batches"
        self.batches_root.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_app_config_mode_transition_defaults_and_normalization(self):
        cfg0 = app_config.load_app_config(self.work, auto_migrate=False)
        self.assertEqual(cfg0["workbench"]["mode_transition"], "wave_flip")

        flat0 = app_config.get_flat_workbench_config(self.work, batches_root=self.batches_root)
        self.assertEqual(flat0["mode_transition"], "wave_flip")

        flat1 = app_config.patch_flat_workbench_config(
            {"mode_transition": "fade_flip"},
            self.work,
            batches_root=self.batches_root,
        )
        self.assertEqual(flat1["mode_transition"], "fade_flip")
        raw = json.loads((self.work / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["workbench"]["mode_transition"], "fade_flip")

        # 非法值自动安全收敛回默认 wave_flip
        flat2 = app_config.patch_flat_workbench_config(
            {"mode_transition": "invalid_scheme"},
            self.work,
            batches_root=self.batches_root,
        )
        self.assertEqual(flat2["mode_transition"], "wave_flip")

    def test_workbench_http_api_config_and_overview_persist_mode_transition(self):
        state = wb_server.WorkbenchState(ROOT, self.batches_root, port=0)
        handler_cls = wb_server.make_handler(state)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def _post(path: str, payload: dict) -> dict:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            def _get(path: str) -> dict:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            r1 = _post("/api/config", {"mode_transition": "fade_flip"})
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["mode_transition"], "fade_flip")
            self.assertEqual(r1["config"]["mode_transition"], "fade_flip")

            ov = _get("/api/overview")
            self.assertEqual(ov["mode_transition"], "fade_flip")
            self.assertEqual(ov["config"]["mode_transition"], "fade_flip")

            r2 = _post("/api/config", {"mode_transition": "wave_flip"})
            self.assertEqual(r2["mode_transition"], "wave_flip")
        finally:
            srv.shutdown()
            srv.server_close()


class TestLauncherSplashAndUiMotionContracts(unittest.TestCase):
    def test_launcher_has_native_splash_and_parallel_boot(self):
        cs = (ROOT / "apps" / "workbench" / "launcher.cs").read_text(encoding="utf-8")
        for token in (
            "class SplashOverlayControl",
            "Task.Run",
            "CheckPortListening",
            "GetActiveTcpListeners",
            "EnsureBackendReady",
            "NavigationCompleted",
            "DismissSplash",
            "Thread.Sleep(80)",
        ):
            self.assertIn(token, cs, f"launcher.cs 缺少关键瞬开载入/并行启动符号：{token}")

    def test_both_topbars_use_symmetric_3col_grid_and_dedicated_center_capsule(self):
        wb_css = (ROOT / "apps" / "workbench" / "static" / "workbench.css").read_text(encoding="utf-8")
        wb_html = (ROOT / "apps" / "workbench" / "index.html").read_text(encoding="utf-8")
        rev_css = (ROOT / "apps" / "review" / "static" / "review.css").read_text(encoding="utf-8")
        rev_html = (ROOT / "apps" / "review" / "index.html").read_text(encoding="utf-8")

        self.assertIn("grid-template-columns:minmax(0,1fr) auto minmax(0,1fr)", wb_css)
        self.assertIn("scrollbar-gutter:stable", wb_css)
        self.assertIn("grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr)", rev_css)
        self.assertIn('id="btnModeFx"', wb_html)
        self.assertIn('id="viewStage"', wb_html)

        # 8904 .top-center 中仅保留模式切换胶囊，迭代徽标与得分胶囊已移出
        top_center = rev_html.split('<div class="top-center">', 1)[1].split("</div>\n\n    <div class=\"top-right\">", 1)[0]
        self.assertIn('id="modeSwitchPill"', top_center)
        self.assertNotIn('id="iterModeBadge"', top_center)
        self.assertNotIn('id="topScorePill"', top_center)

    def test_review_sidebar_uses_gpu_translate_and_no_210ms_jump_timeout(self):
        rev_css = (ROOT / "apps" / "review" / "static" / "review.css").read_text(encoding="utf-8")
        rp_js = (ROOT / "apps" / "review" / "static" / "right_panel.js").read_text(encoding="utf-8")
        cv_js = (ROOT / "apps" / "review" / "static" / "canvas.js").read_text(encoding="utf-8")

        self.assertIn("transform: translateX(100%)", rev_css)
        self.assertIn("transform: translateX(-100%)", rev_css)
        self.assertNotIn("transition: width 0.18s ease", rev_css)
        self.assertNotIn("210", rp_js)
        self.assertIn("animateCanvasToFit", cv_js)
        self.assertIn("getSafeInsets", cv_js)

    def test_workbench_dual_mode_flip_and_page_turn_without_fullscreen_vt_slicing(self):
        st_js = (ROOT / "apps" / "workbench" / "static" / "state.js").read_text(encoding="utf-8")
        ms_js = (ROOT / "apps" / "workbench" / "static" / "modes_schema.js").read_text(encoding="utf-8")
        wb_css = (ROOT / "apps" / "workbench" / "static" / "workbench.css").read_text(encoding="utf-8")

        self.assertIn("function playModeCardFlip", st_js)
        self.assertIn("function playPageTurnTransition", st_js)
        self.assertIn("waveOrigin", st_js)
        self.assertIn("modeFade", st_js)
        self.assertIn("wave_flip", ms_js)
        self.assertIn("fade_flip", ms_js)
        self.assertNotIn("startViewTransition", st_js)
        self.assertNotIn("::view-transition-new(root)", wb_css)
        self.assertIn(".view-stage{", wb_css)
        self.assertIn("function playModeWaveRing", st_js)

    def test_wave_sse_echo_guard_step_overlay_and_vlm_pill_containment(self):
        ov_js = (ROOT / "apps" / "workbench" / "static" / "overview.js").read_text(encoding="utf-8")
        ms_js = (ROOT / "apps" / "workbench" / "static" / "modes_schema.js").read_text(encoding="utf-8")
        tr_js = (ROOT / "apps" / "workbench" / "static" / "train.js").read_text(encoding="utf-8")
        wb_css = (ROOT / "apps" / "workbench" / "static" / "workbench.css").read_text(encoding="utf-8")

        # 1) SSE work_mode 自回声必须识别 WORK_MODE_PENDING，且 WORK_MODE_PENDING 须在 await animDone 后才清空
        self.assertIn("WORK_MODE_PENDING", ov_js)
        self.assertIn("activeModeTarget", ov_js)
        await_idx = ms_js.index("await animDone;")
        clear_idx = ms_js.index("if (WORK_MODE_PENDING === nextMode) WORK_MODE_PENDING = null;")
        self.assertGreater(clear_idx, await_idx)

        # 2) 步骤退场卡强制 position:absolute !important 且不被 #viewCheck.card / #viewIngest.card 覆盖，ResizeObserver 转场期跳过
        self.assertIn(".view-stage > .view-pane.is-leaving{position:absolute !important;", wb_css)
        self.assertNotIn("contain:layout paint", wb_css)
        self.assertNotIn("#viewCheck.card,#viewIngest.card,#viewOverview > #batchCard,#viewTrain > #trainDbCard{position:relative", wb_css)
        self.assertIn("isTransitionActive()", tr_js)

        # 2b) 步骤切换采用错峰横向 Shared-Axis X 滑切，禁止边缘轴 3D 透视旋转把对侧边角拉入步骤条
        st_js = (ROOT / "apps" / "workbench" / "static" / "state.js").read_text(encoding="utf-8")
        pt_block = st_js.split("function playPageTurnTransition(", 1)[1].split("function setView(", 1)[0]
        self.assertNotIn("left center", pt_block)
        self.assertNotIn("right center", pt_block)
        self.assertNotIn("rotateY(", pt_block)
        self.assertIn("fill: 'backwards'", pt_block)
        self.assertIn("delay: inDelay", pt_block)

        # 3) 顶栏 VLM 胶囊内 API 按钮不得被 .btn.sm 的 min-height:31px 撑爆
        self.assertIn(".topbar-actions .btn.sm.vlm-quick-cfg-btn", wb_css)
        self.assertIn("height:25px;min-height:0;", wb_css)
        self.assertIn(".vlm-quick-wrap{", wb_css)
        self.assertIn("overflow:hidden;", wb_css)


if __name__ == "__main__":
    unittest.main()
