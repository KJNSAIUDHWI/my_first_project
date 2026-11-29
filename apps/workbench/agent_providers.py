# -*- coding: utf-8 -*-
"""多 Agent CLI 统一适配、跨环境快探（可选深度扫描）与防竞争冒险多会话调度器。

本文件作为向后兼容门面，具体实现已模块化拆分至：
- apps.workbench.agent_detect: 元数据、密钥脱敏、各 Agent 探测与测试
- apps.workbench.agent_prompt: 命令构造、Computer-Use 提示词与 JSON 输出解析
- apps.workbench.agent_sessions: AiSessionManager 多会话调度器
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.workbench.agent_detect import (  # noqa: E402
    PROVIDER_META,
    PROVIDER_ORDER,
    _INLINE_SECRET_PATTERNS,
    _common_extra_bin_dirs,
    _detect_simple_cli,
    _detect_zcode_builtin_cfg,
    _find_in_dirs,
    _now_str,
    _probe_version,
    _scan_windows_uninstall_registry,
    _which_any,
    detect_all_agents,
    detect_antigravity,
    detect_custom,
    detect_doubao,
    detect_opencode,
    detect_workbuddy,
    detect_zcode,
    extract_inline_secrets,
    scrub_text,
    test_agent_provider,
)
from apps.workbench.agent_prompt import (  # noqa: E402
    _extract_last_json_obj,
    build_agent_command,
    build_computer_use_prompt,
    parse_agent_json_output,
)
from apps.workbench.agent_sessions import AiSessionManager  # noqa: E402

__all__ = [
    "ROOT",
    "PROVIDER_ORDER",
    "PROVIDER_META",
    "_INLINE_SECRET_PATTERNS",
    "_now_str",
    "extract_inline_secrets",
    "scrub_text",
    "_scan_windows_uninstall_registry",
    "_common_extra_bin_dirs",
    "_which_any",
    "_find_in_dirs",
    "_detect_zcode_builtin_cfg",
    "detect_zcode",
    "_detect_simple_cli",
    "detect_opencode",
    "detect_workbuddy",
    "detect_doubao",
    "detect_antigravity",
    "detect_custom",
    "_probe_version",
    "detect_all_agents",
    "test_agent_provider",
    "build_agent_command",
    "build_computer_use_prompt",
    "_extract_last_json_obj",
    "parse_agent_json_output",
    "AiSessionManager",
]
