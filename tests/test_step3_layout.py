# -*- coding: utf-8 -*-
"""20261202-7 专项测试：工作台 Step 3 (#viewOverview) 前台排版重构、纯净 7 节点监控 DAG、
同级处理选项条、全宽蒸馏主工作区、单人折叠协作胶囊与零裸 emoji / 图标契约校验。"""
from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
WB_DIR = ROOT / "apps" / "workbench"
STATIC_DIR = WB_DIR / "static"

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}

# 覆盖常见 Emoji 区块（Pictographs, Emoticons, Transport, Misc Symbols & Dingbats, VS16 等）
EMOJI_RE = re.compile(
    r"[\U0001F300-\U0001FAFF\U0001F1E6-\U0001F1FF\u2600-\u26FF\u2700-\u27BF\uFE0F]"
)


class _DomNode:
    def __init__(self, tag: str, attrs: dict[str, str], parent: "_DomNode | None" = None):
        self.tag = tag
        self.attrs = attrs
        self.parent = parent
        self.children: list[_DomNode] = []

    @property
    def id(self) -> str:
        return self.attrs.get("id", "")

    @property
    def classes(self) -> set[str]:
        return set((self.attrs.get("class") or "").split())

    def iter_descendants(self):
        for ch in self.children:
            yield ch
            yield from ch.iter_descendants()

    def find_by_id(self, target_id: str) -> "_DomNode | None":
        if self.id == target_id:
            return self
        for ch in self.children:
            hit = ch.find_by_id(target_id)
            if hit is not None:
                return hit
        return None

    def has_ancestor_id(self, ancestor_id: str) -> bool:
        cur = self.parent
        while cur is not None:
            if cur.id == ancestor_id:
                return True
            cur = cur.parent
        return False

    def has_ancestor_class(self, cls_name: str) -> bool:
        cur = self.parent
        while cur is not None:
            if cls_name in cur.classes:
                return True
            cur = cur.parent
        return False


class _DomBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _DomNode("document", {})
        self._stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        attr_map = {k: (v or "") for k, v in attrs}
        node = _DomNode(tag.lower(), attr_map, parent=self._stack[-1])
        self._stack[-1].children.append(node)
        if tag.lower() not in VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]):
        attr_map = {k: (v or "") for k, v in attrs}
        node = _DomNode(tag.lower(), attr_map, parent=self._stack[-1])
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag: str):
        t = tag.lower()
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == t:
                del self._stack[i:]
                break


def _parse_html(text: str) -> _DomNode:
    parser = _DomBuilder()
    parser.feed(text)
    parser.close()
    return parser.root


class TestStep3LayoutContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html_text = (WB_DIR / "index.html").read_text(encoding="utf-8")
        cls.wb_css = (STATIC_DIR / "workbench.css").read_text(encoding="utf-8")
        cls.rt_css = (STATIC_DIR / "routing_panel.css").read_text(encoding="utf-8")
        cls.ov_js = (STATIC_DIR / "overview.js").read_text(encoding="utf-8")
        cls.dag_js = (STATIC_DIR / "pipeline_dag.js").read_text(encoding="utf-8")
        cls.rt_js = (STATIC_DIR / "routing_panel.js").read_text(encoding="utf-8")
        cls.icons_js = (ROOT / "apps" / "shared" / "icons.js").read_text(encoding="utf-8")
        cls.dom = _parse_html(cls.html_text)
        cls.view_overview = cls.dom.find_by_id("viewOverview")
        assert cls.view_overview is not None, "#viewOverview missing"

    def test_pure_7_node_monitor_dag_has_no_embedded_switches(self):
        stage = self.view_overview.find_by_id("pipeArchStage")
        self.assertIsNotNone(stage, "#pipeArchStage missing inside #viewOverview")

        expected_nodes = [
            "nodeOrient", "nodeM1", "nodeM2", "nodeM3",
            "nodeApi", "nodeOut", "nodeReview",
        ]
        for nid in expected_nodes:
            node = stage.find_by_id(nid)
            self.assertIsNotNone(node, f"DAG 节点 #{nid} 缺失")
            self.assertIn("arch-node", node.classes)

        # 严禁在 7 节点监控流程图内嵌任何 checkbox / input / button / .node-switch-row
        embedded_controls = [
            el for el in stage.iter_descendants()
            if el.tag in ("input", "button", "select") or "node-switch-row" in el.classes
        ]
        self.assertEqual(
            embedded_controls,
            [],
            f"7 节点监控 DAG 中存在违规内嵌交互控件：{[ (e.tag, e.id, sorted(e.classes)) for e in embedded_controls ]}",
        )

        # 完成后默认收起 DAG（不再为了显示开关而强行展开挤占首屏）
        self.assertNotIn("ARCH_COLLAPSED = !isIterMode", self.dag_js)
        self.assertIn("ARCH_COLLAPSED = true;", self.dag_js)

    def test_unified_processing_options_bar_and_mode_scoping(self):
        opt_bar = self.view_overview.find_by_id("step3OptionsBar")
        self.assertIsNotNone(opt_bar, "#step3OptionsBar missing")
        self.assertTrue(opt_bar.has_ancestor_id("batchCard"))
        self.assertFalse(opt_bar.has_ancestor_id("pipeArchStage"))

        sw_filt = opt_bar.find_by_id("swFilterUnmatchedM3")
        sw_api = opt_bar.find_by_id("swApiPrelabel")
        sw_ocr = opt_bar.find_by_id("swHandwritingOcr")
        btn_ocr = opt_bar.find_by_id("btnRunTranscribeSwitch")
        for name, el in (
            ("swFilterUnmatchedM3", sw_filt),
            ("swApiPrelabel", sw_api),
            ("swHandwritingOcr", sw_ocr),
            ("btnRunTranscribeSwitch", btn_ocr),
        ):
            self.assertIsNotNone(el, f"选项条缺少 #{name}")

        # 过滤无题号框跨模式保留；API 标框蒸馏 & 手写识字 API 严格限定迭代模式 (.iter-only-option)
        self.assertFalse(sw_filt.has_ancestor_class("iter-only-option"))
        self.assertTrue(sw_api.has_ancestor_class("iter-only-option"))
        self.assertTrue(sw_ocr.has_ancestor_class("iter-only-option"))
        self.assertTrue(btn_ocr.has_ancestor_class("iter-only-option"))

        # 改卷模式 CSS 强制隐藏迭代专属选项与蒸馏工作区
        self.assertIn('body[data-work-mode="grading"] .iter-only-option', self.rt_css)
        self.assertIn('body[data-work-mode="grading"] .routing-workspace', self.rt_css)

        # 与 Step 1 #chkFilterUnmatchedM3 及后端接口双向同步
        self.assertIn("chkFilterUnmatchedM3", self.rt_js)
        self.assertIn("/api/routing/switches", self.rt_js)
        self.assertIn("/api/routing/switches", self.ov_js)
        self.assertIn("syncFlowSwitchesUI", self.ov_js)

    def test_full_width_dedicated_distillation_workspace_outside_batch_card(self):
        ws = self.view_overview.find_by_id("routingWorkspace")
        self.assertIsNotNone(ws, "#routingWorkspace missing")
        # 必须为 #viewOverview 直接子级全宽主舞台，绝不挤在 #batchCard 缝隙里
        self.assertIs(ws.parent, self.view_overview, "#routingWorkspace 必须提升为 #viewOverview 直接子容器")
        self.assertFalse(ws.has_ancestor_id("batchCard"))
        self.assertIn("routing-workspace", ws.classes)
        self.assertIn("card", ws.classes)

        # 必备子结构：极简顶栏(版面胶囊 + 统一模型统计栏)、大视野缩放平移画布、右侧可折叠窄配置栏、底部按钮接力执行栏
        for req_id in (
            "routingSummaryText", "btnRoutingRecluster", "btnRoutingAutoPlan", "btnToggleRoutingPanel",
            "routingPreRecGuide", "routingHubBody",
            "rtUnifiedBar", "rtLayoutPills", "rtModelBar", "btnRtJumpDefect", "btnRtToggleDrawer",
            "rtStageShell", "rtCanvasWrap", "rtCanvas", "rtCanvasFloatBar",
            "btnRtZoomIn", "btnRtZoomOut", "rtZoomLabel", "btnRtFitMode", "btnRtPrevPage", "btnRtNextPage", "rtPageLabel",
            "rtConfigDrawer", "rtDrawerCore", "btnRtProbe", "rtAdvDetails", "btnRtOpenRefPicker",
            "routingExecBar", "rtEstCalls", "rtEstCost", "rtMaxCostInput", "btnRoutingStop", "btnRoutingExecute", "rtExecMsg",
            "rtStreamProgWrap", "rtStreamBar",
        ):
            self.assertIsNotNone(ws.find_by_id(req_id), f"#routingWorkspace 缺少 #{req_id}")

        # 确认移除旧版常驻 244px 左侧栏与常驻臃肿横向状态树
        for removed_id in ("rtClusterList", "rtSlotList", "rtTreeDeck", "rtTreeStage", "rtFocusDrawer"):
            self.assertIsNone(ws.find_by_id(removed_id), f"旧版冗余容器 #{removed_id} 应已移除")

        # 预算执行栏独立在 #routingExecBar，且统一使用「开始蒸馏」「AI 自动配置」文案
        exec_bar = ws.find_by_id("routingExecBar")
        self.assertIs(exec_bar.parent, ws)
        self.assertIsNotNone(exec_bar.find_by_id("btnRoutingAutoPlan"))
        self.assertIsNotNone(exec_bar.find_by_id("btnRoutingExecute"))

    def test_solo_collapsed_collab_capsule_and_expandable_panel(self):
        main_area = self.view_overview.find_by_id("overviewMainArea")
        self.assertIsNotNone(main_area, "#overviewMainArea missing")
        self.assertIn("overview-grid", main_area.classes)
        self.assertIn("is-solo", main_area.classes)

        tasks_card = main_area.find_by_id("overviewTasks")
        cap = main_area.find_by_id("btnCollabCapsule")
        panel = main_area.find_by_id("collabPanel")
        self.assertIsNotNone(tasks_card)
        self.assertIsNotNone(cap)
        self.assertIsNotNone(panel)
        self.assertTrue(cap.has_ancestor_id("overviewTasks"))
        self.assertEqual(cap.attrs.get("aria-controls"), "collabPanel")
        self.assertEqual(cap.attrs.get("aria-expanded"), "false")
        self.assertIn("hidden", panel.classes)
        self.assertIsNotNone(panel.find_by_id("onlineList"))
        self.assertIsNotNone(panel.find_by_id("leaderboard"))
        self.assertIsNotNone(panel.find_by_id("btnCloseCollabPanel"))

        # 单人全宽 CSS 与协作者自动展开逻辑
        self.assertIn(".overview-grid.is-solo{grid-template-columns:minmax(0,1fr)}", self.wb_css)
        self.assertIn(".collab-capsule{", self.wb_css)
        self.assertIn(".task-card.is-primary-hero{", self.wb_css)
        self.assertIn("function applyCollabPanelUI(", self.ov_js)
        self.assertIn("role === 'collaborator'", self.ov_js)

    def test_zero_raw_emojis_and_valid_svg_icons_in_touched_files(self):
        # 1) 仅截取 #viewOverview HTML 片段 + 其余 5 个触碰文件，严禁出现裸 emoji
        ov_slice = self.html_text.split('<section id="viewOverview"', 1)[1].split('<section id="viewTrain"', 1)[0]
        targets = {
            "index.html#viewOverview": ov_slice,
            "workbench.css": self.wb_css,
            "routing_panel.css": self.rt_css,
            "overview.js": self.ov_js,
            "pipeline_dag.js": self.dag_js,
            "routing_panel.js": self.rt_js,
        }
        for label, content in targets.items():
            matches = EMOJI_RE.findall(content)
            self.assertEqual(matches, [], f"{label} 包含禁止的裸 emoji：{matches[:10]}")

        # 2) 所有 data-ico / uiIcon() 图标名均须存在于 apps/shared/icons.js
        defined_icons = set(re.findall(r"^\s*([a-zA-Z0-9_]+)\s*:\s*'<", self.icons_js, flags=re.M))
        self.assertTrue(len(defined_icons) >= 40)

        used_html_icons = [
            el.attrs["data-ico"]
            for el in self.view_overview.iter_descendants()
            if "data-ico" in el.attrs
        ]
        used_js_icons = []
        for js_src in (self.ov_js, self.dag_js, self.rt_js):
            used_js_icons.extend(re.findall(r"uiIcon\(\s*['\"]([a-zA-Z0-9_]+)['\"]", js_src))

        missing = sorted({nm for nm in (used_html_icons + used_js_icons) if nm not in defined_icons})
        self.assertEqual(missing, [], f"引用了 icons.js 未定义的 SVG 图标：{missing}")

    def test_canvas_first_step3_and_8904_live_hotreload_contracts(self):
        ws = self.view_overview.find_by_id("routingWorkspace")
        self.assertIsNotNone(ws)
        for req_id in (
            "rtUnifiedBar", "rtModelBar", "rtConfigDrawer", "rtAdvDetails",
            "btnRtOpenRefPicker", "btnRtProbe", "rtCompareTabs", "rtScanBeam",
            "rtRefModal", "btnRtPresetMenu", "btnRoutingAutoPlan", "btnRoutingExecute",
        ):
            self.assertIsNotNone(ws.find_by_id(req_id), f"新版极简工作区缺少 #{req_id}")

        # 确认工作区 HTML 片段彻底去除「版面簇」「Z1」「应用到」等困惑术语
        ws_slice = self.html_text.split('<section id="routingWorkspace"', 1)[1].split('</section>', 1)[0]
        self.assertNotIn("版面簇", ws_slice)
        self.assertNotIn("Z1", ws_slice)
        self.assertNotIn("应用到当前版面", ws_slice)
        self.assertIn("开始蒸馏", ws_slice)
        self.assertIn("AI 自动配置", ws_slice)
        self.assertIn("试跑当前页", ws_slice)
        self.assertIn("带参考图", ws_slice)
        self.assertIn("纯提示词", ws_slice)

        # 验证 8904 审核页接入 routing_plan SSE 热加载 + 几何礼花动效且零裸 emoji
        rev_dir = ROOT / "apps" / "review"
        rev_ai = (rev_dir / "static" / "ai_drawer.js").read_text(encoding="utf-8")
        rev_css = (rev_dir / "static" / "review.css").read_text(encoding="utf-8")
        rev_html = (rev_dir / "index.html").read_text(encoding="utf-8")
        self.assertIn('ev.step === "routing_plan"', rev_ai)
        self.assertIn("spawnReviewDistillCelebrateFX", rev_ai)
        self.assertIn("revCelebrateLayer", rev_html)
        self.assertIn("@keyframes revConfettiFly", rev_css)
        for lbl, src in (("review/ai_drawer.js", rev_ai), ("review/review.css", rev_css)):
            self.assertEqual(EMOJI_RE.findall(src), [], f"{lbl} 包含禁止的裸 emoji")


if __name__ == "__main__":
    unittest.main()
