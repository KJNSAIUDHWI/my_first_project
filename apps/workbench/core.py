# -*- coding: utf-8 -*-
"""工作台核心逻辑（CLI 与 Web 控制中心共用 — 模块化兼容门面）。

子模块分工：
- core_base.py: 基础常量、JSON/配置读写、.env 密钥、网络与事件上报
- core_agents.py: zcode/opencode 探测、流水线租约、诊断提示词
- core_vlm.py: 工作模式、训练库状态、推理参数与 VLM 配置
- core_batches.py: 批次导入/上传/切换与进度/贡献榜汇总
- core_env.py: 环境体检、依赖安装、权重解压与主机硬件信息
"""
from __future__ import annotations

from apps.workbench.core_base import (
    ROOT,
    DEFAULT_BATCHES_ROOT,
    CONFIG_PATH,
    IMAGE_EXTS,
    DEFAULT_SUBJECTS,
    REQUIRED_PACKAGES,
    PIP_MIRRORS,
    WEIGHT_SPECS,
    LEGACY_WEIGHT_FALLBACKS,
    PADDLE_FILES,
    now_str,
    read_json,
    write_json,
    load_config,
    save_config,
    _read_env_key,
    save_env_keys,
    save_env_key,
    _load_diag_module,
    batch_root_dir,
    detect_lan_ip,
    emit_event,
)

from apps.workbench.core_agents import (
    find_opencode,
    _discover_zcode_registry_dirs,
    find_zcode,
    build_zcode_command,
    _pid_alive,
    read_pipeline_lease,
    acquire_pipeline_lease,
    release_pipeline_lease,
    build_agent_prompt,
    copy_to_clipboard,
    launch_opencode,
)

from apps.workbench.core_vlm import (
    get_work_mode,
    resolve_training_db_dir,
    get_training_db_status,
    get_infer_settings,
    _load_vlm_module,
    _load_app_config_module,
    get_vlm_settings,
    save_vlm_settings,
    select_vlm_profile,
    delete_vlm_profile,
    test_vlm_settings,
)

from apps.workbench.core_batches import (
    _file_sha256,
    _sanitize_token,
    _clean_path_str,
    list_batch_image_paths,
    stage_uploaded_file,
    inspect_ingest_path,
    _auto_batch_id,
    ingest_batch,
    ingest_uploaded_images,
    list_batches,
    _safe_batch_dir,
    set_active_batch,
    get_active_batch,
    _count_recognition_progress,
    _count_annotate_progress,
    _DIR_STAT_CACHE,
    _count_choice_or_digit,
    collect_tasks_and_leaderboard,
)

from apps.workbench.core_env import (
    find_7z,
    _resolve_weight_path,
    _pkg_version,
    _IMPORT_PROBE_CACHE,
    verify_runtime_imports,
    _parse_ver_tuple,
    check_environment,
    benchmark_mirrors,
    install_packages,
    find_weight_archive,
    describe_weight_archive,
    delete_weight_archive,
    unpack_weights,
    collect_machine_info,
)
