# -*- coding: utf-8 -*-
"""20261202-9 专项测试：模型训练台 #viewTrain 去杂乱重构契约检验。

覆盖：
1. 顶部单行存储摘要条存在，且手动「初始化子目录」按钮已彻底移除（含 modes_schema.js 保护）；
2. #storageManageModal 存储与目录管理弹窗具备目录配置、三区空间分布与一键安全清理控件；
3. 唯一 5 模块切换栏（m1 / m2 / m3 / m4 / choice）存在，#viewTrain 内零重复模块选择 <select>；
4. 单模块三段式结构（数据就绪 / 启动训练 / 版本对比与上线）+ 双模策略选择器（finetune / coco_retrain）+ 折叠超参；
5. 所有改动文件零裸 emoji，且全部 SVG 图标名均注册于 apps/shared/icons.js。
"""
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

EMOJI_RE = re.compile(
    r"[\U0001F300-\U0001FAFF\U0001F1E6-\U0001F1FF\u2600-\u26FF\u2700-\u27BF\uFE0F]"
)


class _DomNode:
    def __init__(self, tag: str, attrs: dict[str, str], parent: "_DomNode | None" = None):
        self.tag = tag
        self.attrs = attrs
        self.parent = parent
        self.children: list[_DomNode] = []
        self.text_parts: list[str] = []

    @property
    def id(self) -> str:
        return self.attrs.get("id", "")

    @property
    def classes(self) -> set[str]:
        return set((self.attrs.get("class") or "").split())

    def full_text(self) -> str:
        parts = list(self.text_parts)
        for ch in self.children:
            parts.append(ch.full_text())
        return "".join(parts)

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

    def handle_data(self, data: str):
        self._stack[-1].text_parts.append(data)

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


class TestTrainUiLayoutContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html_text = (WB_DIR / "index.html").read_text(encoding="utf-8")
        cls.wb_css = (STATIC_DIR / "workbench.css").read_text(encoding="utf-8")
        cls.train_js = (STATIC_DIR / "train.js").read_text(encoding="utf-8")
        cls.modes_js = (STATIC_DIR / "modes_schema.js").read_text(encoding="utf-8")
        cls.icons_js = (ROOT / "apps" / "shared" / "icons.js").read_text(encoding="utf-8")
        cls.dom = _parse_html(cls.html_text)
        cls.view_train = cls.dom.find_by_id("viewTrain")
        cls.storage_modal = cls.dom.find_by_id("storageManageModal")
        assert cls.view_train is not None, "#viewTrain missing"

    def test_single_line_storage_summary_bar_and_no_manual_init_button(self):
        bar = self.view_train.find_by_id("trainDbCard")
        self.assertIsNotNone(bar, "#trainDbCard missing")
        self.assertIn("train-storage-bar", bar.classes)

        for req_id in (
            "trainDbPathText",
            "trainDbPathKind",
            "trainStorageTotalSize",
            "trainStorageTotalReviewed",
            "chkTrainDbEnabled",
            "btnOpenStorageManage",
            "btnRefreshTrain",
        ):
            self.assertIsNotNone(bar.find_by_id(req_id), f"顶部存储摘要条缺少 #{req_id}")

        # 手动「初始化子目录」按钮必须彻底移除，且 modes_schema.js 不可保留未保护的死绑定
        self.assertIsNone(self.dom.find_by_id("btnInitTrainDbDir"), "手动初始化按钮 #btnInitTrainDbDir 必须彻底移除")
        self.assertNotIn("初始化子目录", self.view_train.full_text())
        self.assertNotIn("btnInitTrainDbDir", self.modes_js)
        self.assertNotIn("trainDbCounts", self.modes_js)
        self.assertIn("renderTrainStorageSummary", self.modes_js)

    def test_storage_manage_modal_structure_and_api_wiring(self):
        modal = self.storage_modal
        self.assertIsNotNone(modal, "#storageManageModal missing")
        self.assertEqual(modal.tag, "dialog")

        for req_id in (
            "btnCloseStorageModal",
            "storageModalTotalBadge",
            "storageDirInput",
            "btnPickTrainDbDir",
            "btnOpenTrainDbDir",
            "btnSaveStorageDir",
            "btnResetStorageDir",
            "storageDataSize",
            "storageDataTasks",
            "storageTrainSize",
            "storageModelsSize",
            "storageProtectedSummary",
            "chkCleanFailedRuns",
            "chkCleanStaleLastPt",
            "chkCleanDupCandidates",
            "storageReclaimPreview",
            "btnRunStorageClean",
        ):
            self.assertIsNotNone(modal.find_by_id(req_id), f"#storageManageModal 缺少 #{req_id}")

        self.assertIn("/api/train/storage", self.train_js)
        self.assertIn("/api/train/storage/clean", self.train_js)
        self.assertIn("clean_failed_runs", self.train_js)
        self.assertIn("clean_stale_last_pt", self.train_js)
        self.assertIn("clean_duplicate_candidates", self.train_js)
        self.assertIn("run_ids", self.train_js)

    def test_unique_5_module_switcher_and_zero_duplicate_module_selects(self):
        switcher = self.view_train.find_by_id("trainModuleSwitcher")
        self.assertIsNotNone(switcher, "#trainModuleSwitcher missing")
        self.assertEqual(switcher.attrs.get("role"), "tablist")

        tabs = [
            el for el in switcher.iter_descendants()
            if el.tag == "button" and "train-mod-tab" in el.classes
        ]
        tasks = [el.attrs.get("data-task") for el in tabs]
        self.assertEqual(tasks, ["m1", "m2", "m3", "m4", "choice"])

        # 旧版重复模块选择器与分离式抽屉必须彻底清除
        for forbidden_id in ("trainTaskSelect", "prelabelTask", "drawerOptionalChoiceTrain", "trainModuleGrid"):
            self.assertIsNone(self.view_train.find_by_id(forbidden_id), f"旧版冗余控件 #{forbidden_id} 必须移除")

        # 严禁 #viewTrain 内出现任何包含模块选项 (m1..m4/choice) 的 <select> 下拉框
        module_tokens = {"m1", "m2", "m3", "m4", "choice"}
        for sel in self.view_train.iter_descendants():
            if sel.tag != "select":
                continue
            opt_vals = {
                opt.attrs.get("value", "").strip().lower()
                for opt in sel.iter_descendants()
                if opt.tag == "option"
            }
            overlap = opt_vals & module_tokens
            self.assertEqual(
                overlap,
                set(),
                f"#viewTrain 内的 <select id='{sel.id}'> 违规包含模块选项：{sorted(overlap)}",
            )

    def test_three_step_single_module_workspace_and_dual_strategy_selector(self):
        ws = self.view_train.find_by_id("trainWorkspace")
        self.assertIsNotNone(ws, "#trainWorkspace missing")

        step1 = ws.find_by_id("trainStepData")
        step2 = ws.find_by_id("trainStepStart")
        step3 = ws.find_by_id("trainStepCompare")
        self.assertIsNotNone(step1, "缺少第 1 步 #trainStepData")
        self.assertIsNotNone(step2, "缺少第 2 步 #trainStepStart")
        self.assertIsNotNone(step3, "缺少第 3 步 #trainStepCompare")

        self.assertIn("数据就绪", step1.full_text())
        self.assertIn("启动训练", step2.full_text())
        self.assertIn("版本对比与上线", step3.full_text())

        # Step 1：核心数据操作与折叠离线预标注抽屉
        for req_id in (
            "trainStatReviewed",
            "trainStatOldNew",
            "trainStatPending",
            "trainStatWeight",
            "trainDataHintText",
            "btnSyncBatchTrain",
            "btnPrepareM4",
            "btnGoAnnotateSelected",
            "btnOpenChoiceFromTrain",
            "drawerLegacyPrelabel",
        ):
            self.assertIsNotNone(step1.find_by_id(req_id), f"Step 1 缺少 #{req_id}")

        # Step 2：双模策略选择器（finetune / coco_retrain）+ 单行预估 + 折叠超参
        strat_box = step2.find_by_id("trainStrategySelector")
        self.assertIsNotNone(strat_box)
        ft_card = strat_box.find_by_id("strategyCardFinetune")
        coco_card = strat_box.find_by_id("strategyCardCoco")
        self.assertIsNotNone(ft_card)
        self.assertIsNotNone(coco_card)
        self.assertEqual(ft_card.attrs.get("data-train-mode"), "finetune")
        self.assertEqual(coco_card.attrs.get("data-train-mode"), "coco_retrain")

        adv_drawer = step2.find_by_id("drawerTrainAdvParams")
        self.assertIsNotNone(adv_drawer)
        self.assertEqual(adv_drawer.tag, "details")
        for req_id in (
            "trainPreviewText",
            "btnStartTrain",
            "btnStopTrain",
            "btnOpenMonitor",
            "trainEpochs",
            "trainLr",
            "trainFreeze",
            "trainBatch",
            "trainImgsz",
            "trainReplayRatio",
            "trainNewSampleRepeat",
            "trainScale",
            "trainTranslate",
            "trainDegrees",
        ):
            self.assertIsNotNone(step2.find_by_id(req_id), f"Step 2 缺少 #{req_id}")

        # Step 3：当前模块历史记录与防遗忘双验证对比
        for req_id in ("trainOnlineSummary", "btnRollbackSelected", "trainRunsTable", "trainRunsBody"):
            self.assertIsNotNone(step3.find_by_id(req_id), f"Step 3 缺少 #{req_id}")

        # JS 接口闭环校验
        for token in (
            "/api/train/overview",
            "/api/train/strategy-preview",
            "/api/train/start",
            "/api/train/deploy",
            "/api/train/rollback",
            "forgetting_alert",
            "old_val",
            "new_val",
            "cold_start_fallback",
            "navigateInShell(url)",
            "isTransitionActive()",
        ):
            self.assertIn(token, self.train_js, f"train.js 缺少关键契约符号：{token}")

    def test_zero_raw_emojis_and_valid_svg_icons_in_touched_files(self):
        train_slice = self.html_text.split('<section id="viewTrain"', 1)[1].split("</section>\n  </div>", 1)[0]
        modal_slice = self.html_text.split('<dialog id="storageManageModal"', 1)[1].split("</dialog>", 1)[0]

        targets = {
            "index.html#viewTrain": train_slice,
            "index.html#storageManageModal": modal_slice,
            "train.js": self.train_js,
            "modes_schema.js": self.modes_js,
            "workbench.css": self.wb_css,
        }
        for label, content in targets.items():
            matches = EMOJI_RE.findall(content)
            self.assertEqual(matches, [], f"{label} 包含禁止的裸 emoji：{matches[:10]}")

        defined_icons = set(re.findall(r"^\s*([a-zA-Z0-9_]+)\s*:\s*'<", self.icons_js, flags=re.M))
        self.assertGreaterEqual(len(defined_icons), 40)

        used_html_icons = [
            el.attrs["data-ico"]
            for root in (self.view_train, self.storage_modal)
            for el in root.iter_descendants()
            if "data-ico" in el.attrs
        ]
        used_js_icons = re.findall(r"uiIcon\(\s*['\"]([a-zA-Z0-9_]+)['\"]", self.train_js)

        missing = sorted({nm for nm in (used_html_icons + used_js_icons) if nm not in defined_icons})
        self.assertEqual(missing, [], f"引用了 icons.js 未定义的 SVG 图标：{missing}")


if __name__ == "__main__":
    unittest.main()
