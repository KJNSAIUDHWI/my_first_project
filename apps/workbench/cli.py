# -*- coding: utf-8 -*-
"""自动改卷统一工作台 CLI（与网页控制中心统一联动、支持机器可读 JSON 与 AI 帮手接入）。

用法示例：
    python -m apps.workbench serve --open
    python -m apps.workbench check [--deep] [--json]
    python -m apps.workbench status [--json]
    python -m apps.workbench doctor [--json]
    python -m apps.workbench capabilities [--json]
    python -m apps.workbench vlm-test [--json]
    python -m apps.workbench ingest --source D:\新试卷 --subject 物理 [--name 期中物理] [--dry-run] [--json]
    python -m apps.workbench run [--batch <batch_id>] [--detach] [--json]
    python -m apps.workbench retry [--batch <batch_id>] [--detach] [--json]
    python -m apps.workbench stop [--json]
    python -m apps.workbench benchmark [--samples 4] [--detach] [--json]
    python -m apps.workbench open <review|annotate|choice|monitor> [--m m1] [--no-browser]
    python -m apps.workbench agent-prompt [--mode plan|guarded] [--note ...] [--launch] [--json]
    python -m apps.workbench runs [list|show <run_id>] [--batch <batch_id>] [--json]
    python -m apps.workbench logs [--run <run_id>] [--batch <batch_id>] [--level ERROR] [--page p141] [--json]

命令实现已模块化拆分至：
- apps.workbench.cli_common: 脱敏、HTTP 客户端、格式化输出与轮询
- apps.workbench.cli_ops: 环境检查、状态、批次导入、识别流水线与日志
- apps.workbench.cli_config: 配置、权重、多 Agent、离屏截图与 UI 协同
- apps.workbench.cli_review_schema: 8904 同构审阅、试卷结构/答案与记忆
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from apps.workbench import agent_providers, capture as capture_mod, core, server as wb_serve  # noqa: E402
from apps.workbench.cli_common import (  # noqa: E402
    _SENSITIVE_CLI_FLAGS,
    _emit_output,
    _hub_alive,
    _hub_request,
    _hub_url,
    _poll_hub_pipeline,
    _review_request,
    _sanitize_argv,
)
from apps.workbench.cli_config import (  # noqa: E402
    cmd_agents,
    cmd_capture,
    cmd_config,
    cmd_ui,
    cmd_weights,
)
from apps.workbench.cli_ops import (  # noqa: E402
    cmd_agent_prompt,
    cmd_benchmark,
    cmd_capabilities,
    cmd_check,
    cmd_doctor,
    cmd_ingest,
    cmd_logs,
    cmd_open,
    cmd_prelabel,
    cmd_repair_pip,
    cmd_retry,
    cmd_run,
    cmd_runs,
    cmd_status,
    cmd_stop,
    cmd_train,
    cmd_update,
    cmd_vlm_test,
)
from apps.workbench.cli_review_schema import (  # noqa: E402
    cmd_memory,
    cmd_review,
    cmd_schema,
)
from apps.workbench.cli_routing import cmd_routing  # noqa: E402
from engine import run_log  # noqa: E402

def main():
    t0 = time.monotonic()
    # 共享全局参数父解析器：无论放在子命令前还是子命令后均有效（彻底消除 --hub 位置坑）
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--hub", default=argparse.SUPPRESS, help="本地工作台控制中心地址（默认 http://127.0.0.1:8888）")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出统一机器可读 JSON")
    common.add_argument("--quiet", action="store_true", default=argparse.SUPPRESS, help="静默非关键输出")
    common.add_argument("--no-color", action="store_true", default=argparse.SUPPRESS, help="禁用颜色输出")
    common.add_argument("--timeout", type=float, default=argparse.SUPPRESS, help="HTTP 请求超时（秒）")

    ap = argparse.ArgumentParser(description="自动改卷统一工作台（GUI/CLI 统一 Hub 入口）")
    ap.add_argument("--hub", default="http://127.0.0.1:8888", help="本地工作台控制中心地址")
    ap.add_argument("--json", action="store_true", default=False, help="输出统一机器可读 JSON")
    ap.add_argument("--quiet", action="store_true", default=False, help="静默非关键输出")
    ap.add_argument("--no-color", action="store_true", default=False, help="禁用颜色输出")
    ap.add_argument("--timeout", type=float, default=30.0, help="HTTP 请求超时（秒）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", parents=[common], help="启动工作台控制中心")
    p_serve.add_argument("--port", type=int, default=8888)
    p_serve.add_argument("--open", action="store_true")

    p_chk = sub.add_parser("check", parents=[common], help="检查运行环境与模型权重并回写工作台")
    p_chk.add_argument("--deep", action="store_true", help="执行真实 import 深度校验")

    p_pip = sub.add_parser("repair-pip", parents=[common], help="测速选源自动安装缺失 Python 包")
    p_pip.add_argument("packages", nargs="*")
    p_pip.add_argument("--dry-run", action="store_true", help="仅列出待安装包不实际安装")

    p_ag = sub.add_parser("agent-prompt", parents=[common], help="生成脱敏诊断提示词与 ZCode 命令")
    p_ag.add_argument("--launch", action="store_true")
    p_ag.add_argument("--note", default="")
    p_ag.add_argument("--mode", default="plan", choices=["plan", "guarded"])

    p_ing = sub.add_parser("ingest", parents=[common], help="非破坏性导入并统一命名新试卷")
    p_ing.add_argument("--source", required=True, help="原始试卷照片文件夹")
    p_ing.add_argument("--subject", required=True, help="学科（如 物理/数学/化学）")
    p_ing.add_argument("--name", default=None, help="自定义批次名")
    p_ing.add_argument("--dry-run", action="store_true", help="仅预览扫描结果不实际写入")

    p_run = sub.add_parser("run", parents=[common], help="通过 Hub（或共享租约）运行自动识别流水线")
    p_run.add_argument("--batch", default=None)
    p_run.add_argument("--vlm-profile", default=None, help="本次识别使用的 VLM 档案 ID（任务开始前指定）")
    p_run.add_argument("--detach", action="store_true", help="提交到 Hub 后立即返回不等待结束")

    p_rty = sub.add_parser("retry", parents=[common], help="仅补跑失败或结构异常题块（自动单题降级）")
    p_rty.add_argument("--batch", default=None)
    p_rty.add_argument("--concurrency", type=int, default=None)
    p_rty.add_argument("--vlm-profile", default=None, help="本次补跑使用的 VLM 档案 ID")
    p_rty.add_argument("--detach", action="store_true")

    sub.add_parser("stop", parents=[common], help="停止工作台正在运行的识别/补跑任务")

    p_bench = sub.add_parser("benchmark", parents=[common], help="运行零 API 费用本机性能压测")
    p_bench.add_argument("--samples", type=int, default=4)
    p_bench.add_argument("--detach", action="store_true")

    p_vt = sub.add_parser("vlm-test", parents=[common], help="测试视觉大模型 API 连通性（64x64 图）")
    p_vt.add_argument("--vlm-profile", "--profile", dest="vlm_profile", default="", help="测试指定 VLM 档案 ID（默认测当前激活档案）")

    sub.add_parser("status", parents=[common], help="查看当前批次、各审核进度与在线成员")

    p_doc = sub.add_parser("doctor", parents=[common], help="输出本机硬件/Python/ZCode/端口等诊断信息")
    p_doc.add_argument("--probe-zcode", action="store_true", help="同时探测 ZCode 版本号")

    sub.add_parser("capabilities", parents=[common], help="输出 CLI 机器可读能力清单")

    p_runs = sub.add_parser("runs", parents=[common], help="查询历史运行 run 列表或详情")
    p_runs.add_argument("action", nargs="?", default="list", choices=["list", "show"])
    p_runs.add_argument("run_id", nargs="?", default="")
    p_runs.add_argument("--batch", default=None)
    p_runs.add_argument("--limit", type=int, default=50)

    p_logs = sub.add_parser("logs", parents=[common], help="查询统一事件日志（runs + cli/ai）")
    p_logs.add_argument("--run", default="")
    p_logs.add_argument("--batch", default="")
    p_logs.add_argument("--level", default="")
    p_logs.add_argument("--event", default="")
    p_logs.add_argument("--page", default="")
    p_logs.add_argument("--grid", default="")
    p_logs.add_argument("-q", "--query", default="")
    p_logs.add_argument("--limit", type=int, default=100)

    p_op = sub.add_parser("open", parents=[common], help="一键启动并打开指定审核页")
    p_op.add_argument("task", choices=["review", "annotate", "choice", "monitor"])
    p_op.add_argument("--m", default="m1", choices=["m1", "m2", "m3", "m4"])
    p_op.add_argument("--no-browser", action="store_true")

    p_pre = sub.add_parser("prelabel", parents=[common], help="执行训练数据 API 伪标注（M3/M4）或 YOLO 预标注（M1/M2）")
    p_pre.add_argument("--task", default="m4", choices=["m1", "m2", "m3", "m4"])
    p_pre.add_argument("--engine", default="auto", choices=["auto", "vlm_api", "yolo"])
    p_pre.add_argument("--prepare-m4", action="store_true", help="M4 时先从已审 M3 大题框自动切出单题裁图")
    p_pre.add_argument("--limit", type=int, default=0, help="最多处理张数（0=全部）")
    p_pre.add_argument("--max-cost", type=float, default=0.0, help="预算上限（元 CNY，0=不限）")
    p_pre.add_argument("--overwrite", action="store_true", help="重跑尚未审核的预标注（绝不覆盖已审）")
    p_pre.add_argument("--m3-mode", default="block_only", choices=["block_only", "block_and_num"])
    p_pre.add_argument("--vlm-profile", default=None, help="本次 API 预标注使用的 VLM 档案 ID")
    p_pre.add_argument("--detach", action="store_true", help="通过 Hub 后台运行并立即返回")

    p_cfg = sub.add_parser("config", parents=[common], help="查看/修改配置、管理多 VLM 档案或整包导入导出配置")
    p_cfg.add_argument("action", nargs="?", default="get", choices=["get", "set", "profiles", "set-vlm", "select-vlm", "delete-vlm", "import", "export"])
    p_cfg.add_argument("--profile", "--vlm-profile", dest="profile", default="", help="VLM 档案 ID（如 doubao / mimo / relay_1）")
    p_cfg.add_argument("--label", default="", help="VLM 档案显示名称")
    p_cfg.add_argument("--no-activate", action="store_true", help="set-vlm 时仅保存该档案，不切换当前生效模型")
    p_cfg.add_argument("--provider", default="")
    p_cfg.add_argument("--base-url", default="")
    p_cfg.add_argument("--model", default="")
    p_cfg.add_argument("--api-key", default="")
    p_cfg.add_argument("--api-key-env", default="")
    p_cfg.add_argument("--infer-device", default=None)
    p_cfg.add_argument("--yolo-batch", type=int, default=None)
    p_cfg.add_argument("--cpu-workers", type=int, default=None)
    p_cfg.add_argument("--api-concurrency", type=int, default=None)
    p_cfg.add_argument("--agent-provider", default=None)
    p_cfg.add_argument("--agent-path", action="append", default=[], help="手动配置 Agent 路径，格式如 zcode=D:\\Dev\\Zcode")
    p_cfg.add_argument("--custom-agent-cmd", default=None)
    p_cfg.add_argument("--ai-mode", default=None, choices=["yolo", "guarded", "plan"])
    p_cfg.add_argument("--ai-screenshot", default=None)
    p_cfg.add_argument("--work-mode", default=None, choices=["grading", "iteration"])
    p_cfg.add_argument("--memory-crops", default=None)
    p_cfg.add_argument("--training-db-dir", default=None)
    p_cfg.add_argument("--file", default="", help="import 时指定 JSON 配置包或 .env 文件")
    p_cfg.add_argument("--out", default="", help="export 时输出路径")
    p_cfg.add_argument("--include-secrets", action="store_true", help="export 时包含明文 API Key（用于迁移到另一台电脑）")
    p_cfg.add_argument("--test", action="store_true", help="写入 VLM 密钥后立刻测试视觉连通性")

    p_wt = sub.add_parser("weights", parents=[common], help="查看、校验解压或可选清理根目录模型权重压缩包")
    p_wt.add_argument("action", nargs="?", default="unpack", choices=["status", "unpack", "clean"])
    p_wt.add_argument("--password", default="", help="加密权重包解压密码（未加密 .zip 可留空）")
    p_wt.add_argument("--delete-archive", action="store_true", help="unpack 校验解压全部自训模型就绪后自动删除原压缩包（默认保留）")

    p_agts = sub.add_parser("agents", parents=[common], help="快探或测试本机可用 CLI Agent")
    p_agts.add_argument("action", nargs="?", default="list", choices=["list", "test"])
    p_agts.add_argument("provider", nargs="?", default="")
    p_agts.add_argument("--deep", action="store_true", help="可选扩展扫描常见开发目录（默认快探不扫盘）")
    p_agts.add_argument("--probe-version", action="store_true")

    p_cap = sub.add_parser("capture", parents=[common], help="后台离屏无遮挡截图（与前台实时状态一致）并导出元素清单")
    p_cap.add_argument("--target", default="workbench", choices=["workbench", "review"])
    p_cap.add_argument("--mode", default="auto", choices=["auto", "ui", "canvas"])
    p_cap.add_argument("--page", default="")
    p_cap.add_argument("--item", default="")
    p_cap.add_argument("--selector", default="")
    p_cap.add_argument("--crop", default=None, help="裁切区域 x1,y1,x2,y2（像素或 0~1 比例）")
    p_cap.add_argument("--som", action="store_true", help="在离屏图上叠加可交互元素数字标号")
    p_cap.add_argument("--with-elements", action="store_true", default=True, help="附带导出可交互元素清单（默认开启）")
    p_cap.add_argument("--no-elements", action="store_true")
    p_cap.add_argument("--view", default="", choices=["", "check", "ingest", "overview", "train"], help="仅在离屏预览中切换工作台视图（不改前台）")
    p_cap.add_argument("--work-mode", default="", choices=["", "grading", "iteration"], help="仅在离屏预览中切换改试卷/模型迭代皮肤（不写配置）")
    p_cap.add_argument("--dialog", default="", choices=["", "ai", "vlm", "lan", "schema", "mem", "guide", "update"], help="仅在离屏预览中展开指定弹窗/抽屉")
    p_cap.add_argument("--expand-arch", action="store_true", help="离屏预览工作台总览时展开 7 节点数据流向图")
    p_cap.add_argument("--overview", default="", choices=["", "0", "1"], help="离屏预览 8904 时控制右侧整页总览栏开关")
    p_cap.add_argument("--full-page", action="store_true", help="按内容总高度自动扩展视口截完整长图")
    p_cap.add_argument("--width", type=int, default=1440)
    p_cap.add_argument("--height", type=int, default=900)
    p_cap.add_argument("--wait-ms", type=int, default=1200)
    p_cap.add_argument("--client-id", default="")
    p_cap.add_argument("--review-url", default="http://127.0.0.1:8904")
    p_cap.add_argument("--out", default=None)

    p_ui = sub.add_parser("ui", parents=[common], help="查询前台 UI 状态或向浏览器投送焦点/导航/点击指令")
    p_ui.add_argument("action", nargs="?", default="state", choices=["state", "focus", "navigate", "click", "toast"])
    p_ui.add_argument("--target", default="workbench", choices=["workbench", "review"])
    p_ui.add_argument("--selector", default="")
    p_ui.add_argument("--page", default="")
    p_ui.add_argument("--item", default="")
    p_ui.add_argument("--view", default="")
    p_ui.add_argument("--label", default="")
    p_ui.add_argument("--client-id", default="")
    p_ui.add_argument("--force-nav", action="store_true")
    p_ui.add_argument("--review-url", default="http://127.0.0.1:8904")

    p_rev = sub.add_parser("review", parents=[common], help="8904 审阅页同构数据操作（页级锁 + SSE 实时映射 GUI）")
    p_rev.add_argument("action", nargs="?", default="status", choices=["status", "page", "set-text", "set-blank", "set-choice", "delete-box", "re-ocr", "re-ocr-subbox", "prelabel-child", "purge-unmatched", "judge-blank", "grading", "confirm", "nav"])
    p_rev.add_argument("--page", default="")
    p_rev.add_argument("--item", default="")
    p_rev.add_argument("--sub", default="无小题号")
    p_rev.add_argument("--blank", default="1")
    p_rev.add_argument("--target-slot", action="append", default=[], help="多空联合重识别目标槽位，格式 sub:blank，可重复")
    p_rev.add_argument("--target-level", default="auto", choices=["auto", "m3", "m4"], help="prelabel-child 目标子层级（默认按父框自动选择）")
    p_rev.add_argument("--box", default="", help="大框内真子集小框像素坐标 x1,y1,x2,y2")
    p_rev.add_argument("--scope", default="page", choices=["page", "batch"])
    p_rev.add_argument("--slot", default="choice", help="judge-blank 槽位（choice 或 sub:blank）")
    p_rev.add_argument("--judge", default="correct", choices=["correct", "partial", "wrong", "auto"])
    p_rev.add_argument("--score", type=float, default=None)
    p_rev.add_argument("--text", default="")
    p_rev.add_argument("--answer", default="")
    p_rev.add_argument("--label", default="已订正")
    p_rev.add_argument("--box-index", type=int, default=None)
    p_rev.add_argument("--expected-rev", type=int, default=None)
    p_rev.add_argument("--reviewer", default="AI助手")
    p_rev.add_argument("--review-url", default="http://127.0.0.1:8904")

    p_sc = sub.add_parser("schema", parents=[common], help="试卷标准答案/结构配置、PDF提取与成绩导出")
    p_sc.add_argument("action", nargs="?", default="get", choices=["get", "set", "parse-pdf", "grade", "export-csv"])
    p_sc.add_argument("--batch", default="")
    p_sc.add_argument("--file", default="")
    p_sc.add_argument("--out", default="")
    p_sc.add_argument("--partial-ratio", type=float, default=None, help="多选题漏选给分比例（默认 0.5）")
    p_sc.add_argument("--vlm", action="store_true", help="parse-pdf 时直接调用视觉大模型解析为 JSON")

    p_mem = sub.add_parser("memory", parents=[common], help="改卷内存暂存 Crop 预检与并发预算评估")
    p_mem.add_argument("action", nargs="?", default="preflight", choices=["preflight"])
    p_mem.add_argument("--batch", default="")

    p_rt = sub.add_parser("routing", parents=[common], help="Step 3 版面分组状态树、AI 体检分配、单图探测、增量 API 蒸馏与手写识字（CLI/GUI 同构）")
    p_rt.add_argument("action", nargs="?", default="status", choices=["status", "cluster", "view", "select", "tree", "probe", "auto-plan", "execute", "transcribe", "filter-unmatched"])
    p_rt.add_argument("--batch", default="")
    p_rt.add_argument("--on", action="store_true", help="配合 filter-unmatched：开启过滤无题号 M3 框")
    p_rt.add_argument("--off", action="store_true", help="配合 filter-unmatched：关闭过滤并还原无题号 M3 框")
    p_rt.add_argument("--cluster", default="", help="版面 ID（如 c1）")
    p_rt.add_argument("--page", default="", help="页面 ID（如 p000）")
    p_rt.add_argument("--level", default="m3", choices=["m1", "m2", "m3", "m4", "all"], help="显示层级")
    p_rt.add_argument("--slot", default="", help="区域槽位 ID（如 z1, z2）")
    p_rt.add_argument("--stage", default="", choices=["", "m1", "m2", "m3", "m4"], help="配合 tree：目标层级（m1/m2/m3/m4）")
    p_rt.add_argument("--engine", default="", choices=["", "yolo", "vlm_api", "skip"], help="配合 tree：目标引擎")
    p_rt.add_argument("--classes", default="", help="配合 tree：逗号分隔细粒度类别 ID（如 5 或 5,6 或 2,3）")
    p_rt.add_argument("--scope", default="", choices=["", "defective_only", "selected", "all_zones"], help="配合 tree：M2/M3 作用区")
    p_rt.add_argument("--input-mode", default="", choices=["", "with_ref", "prompt_only"], help="配合 tree：API 输入模式（带参考图 / 纯提示词）")
    p_rt.add_argument("--tree-action", default="update", choices=["update", "copy_to_all", "save_default", "reset_yolo"], help="配合 tree：操作类型")
    p_rt.add_argument("--m3", default=None, choices=["yolo", "vlm_api"], help="该槽位 M3 引擎")
    p_rt.add_argument("--m4", default=None, choices=["skip", "vlm_api"], help="该槽位可选 M4 引擎")
    p_rt.add_argument("--reason", default=None, help="选区理由（映射到 GUI 徽标）")
    p_rt.add_argument("--actor", default="ai", help="操作者标识（ai / cli / gui）")
    p_rt.add_argument("--message", default="", help="同步到前台横幅与画布的说明")
    p_rt.add_argument("--max-cost", type=float, default=0.0, help="增量 API 标框预算上限（元 CNY）")
    p_rt.add_argument("--m3-mode", default="block_and_num", choices=["block_only", "block_and_num"])
    p_rt.add_argument("--only-missing", action="store_true", help="transcribe 时跳过位置未变且已转录的 M3 题块")
    p_rt.add_argument("--vlm-profile", default=None, help="本次路由蒸馏/识字使用的 VLM 档案 ID")
    p_rt.add_argument("--reset", action="store_true", help="cluster 时重置已有选区为全本地 YOLO")
    p_rt.add_argument("--detach", action="store_true", help="提交后台任务后立即返回")

    p_tr = sub.add_parser("train", parents=[common], help="预览/启动模型双模训练，或查看/安全清理训练空间")
    p_tr.add_argument("action", nargs="?", default="plan", choices=["plan", "start", "storage", "clean"])
    p_tr.add_argument("--task", default="", choices=["", "m1", "m2", "m3", "m4", "choice"])
    p_tr.add_argument("--train-mode", default="finetune", choices=["finetune", "coco_retrain"], help="训练模式：默认 finetune 防遗忘微调，可选 coco_retrain 从 COCO 底座全量重训")
    p_tr.add_argument("--purpose", default=None)
    p_tr.add_argument("--epochs", type=int, default=None)
    p_tr.add_argument("--imgsz", type=int, default=None)
    p_tr.add_argument("--batch", type=int, default=None)
    p_tr.add_argument("--device", default=None)
    p_tr.add_argument("--lr", type=float, default=None)
    p_tr.add_argument("--freeze", type=int, default=None)
    p_tr.add_argument("--patience", type=int, default=None)
    p_tr.add_argument("--scale", type=float, default=None)
    p_tr.add_argument("--translate", type=float, default=None)
    p_tr.add_argument("--degrees", type=float, default=None)
    p_tr.add_argument("--fliplr", type=float, default=None)
    p_tr.add_argument("--replay-ratio", type=float, default=None)
    p_tr.add_argument("--replay-max-old", type=int, default=None)
    p_tr.add_argument("--no-replay", action="store_true")
    p_tr.add_argument("--new-sample-repeat", type=int, default=None)
    p_tr.add_argument("--skip-dual-eval", action="store_true")
    p_tr.add_argument("--failed-runs", action="store_true", help="train clean: 清理失败/中止/未完成训练记录")
    p_tr.add_argument("--stale-last-pt", action="store_true", help="train clean: 清理已完成 run 中的冗余 last.pt")
    p_tr.add_argument("--duplicate-candidates", action="store_true", help="train clean: 清理 models/ 下重复或未引用候补权重")
    p_tr.add_argument("--all", dest="clean_all", action="store_true", help="train clean: 一键清理全部安全可回收项")
    p_tr.add_argument("--run", dest="run_ids", action="append", default=[], help="train clean: 指定删除单个废弃 run 目录名（可重复）")
    p_tr.add_argument("--detach", action="store_true", help="通过 Hub 后台启动训练并立即返回")

    p_upd = sub.add_parser("update", parents=[common], help="检查并一键获取 GitHub 最新版本（支持 Git 与绿色压缩包双通道）")
    p_upd.add_argument("action", nargs="?", default="check", choices=["check", "apply"])
    p_upd.add_argument("--no-fetch", action="store_true", help="check 时跳过 git fetch，仅对比本地缓存")
    p_upd.add_argument("--stash", action="store_true", help="Git 模式下允许自动 git stash 本地未提交改动后再拉取")

    args = ap.parse_args()
    if args.cmd == "serve":
        wb_serve.run_server(port=args.port, open_browser=args.open)
        return 0
    return {
        "check": cmd_check,
        "repair-pip": cmd_repair_pip,
        "agent-prompt": cmd_agent_prompt,
        "ingest": cmd_ingest,
        "run": cmd_run,
        "retry": cmd_retry,
        "stop": cmd_stop,
        "benchmark": cmd_benchmark,
        "vlm-test": cmd_vlm_test,
        "status": cmd_status,
        "doctor": cmd_doctor,
        "capabilities": cmd_capabilities,
        "runs": cmd_runs,
        "logs": cmd_logs,
        "open": cmd_open,
        "prelabel": cmd_prelabel,
        "config": cmd_config,
        "weights": cmd_weights,
        "agents": cmd_agents,
        "capture": cmd_capture,
        "ui": cmd_ui,
        "review": cmd_review,
        "schema": cmd_schema,
        "memory": cmd_memory,
        "routing": cmd_routing,
        "train": cmd_train,
        "update": cmd_update,
    }[args.cmd](args, t0)


if __name__ == "__main__":
    raise SystemExit(main())
