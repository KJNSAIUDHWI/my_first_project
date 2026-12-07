# -*- coding: utf-8 -*-
"""自动改卷 · 云端协作服务、零知识加密与全量 YOLO 数据仓库推拉同步 CLI 入口。

用法示例：
  python -m apps.cloud init --root /opt/autograde-data
  python -m apps.cloud serve --host 0.0.0.0 --port 15498 --root /opt/autograde-data
  python -m apps.cloud enable-crypto --ssh autograde-vps
  python -m apps.cloud push --ssh autograde-vps --all-tasks [--include-choice] [--batch 体验演示10张]
  python -m apps.cloud push --ssh autograde-vps --task m4 [--publish]
  python -m apps.cloud pull --ssh autograde-vps --all-tasks [--full] [--dest ./data]
  python -m apps.cloud pull --ssh autograde-vps --batch 体验演示10张
  python -m apps.cloud push-vlm --ssh autograde-vps
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from apps.cloud.auth import CloudAuthStore  # noqa: E402
from apps.cloud.server import make_cloud_server  # noqa: E402
from apps.cloud.sync import (  # noqa: E402
    ALL_SYNC_TASKS,
    ALL_YOLO_TASKS,
    deploy_code_remote,
    enable_crypto_remote,
    fetch_remote_crypto_meta,
    pull_batch_remote,
    pull_task_remote,
    push_batch_remote,
    push_task_remote,
    push_vlm_profile_remote,
    unlock_remote_data_key,
)


def _resolve_passcode(arg_val: str | None, *, prompt: str = "请输入云端访问口令（用于本地解封密钥，不发往服务器）：") -> str:
    val = str(arg_val or os.environ.get("AUTOGRADE_CLOUD_PASSCODE") or "").strip()
    if val:
        return val
    if sys.stdin.isatty():
        return getpass.getpass(prompt).strip()
    return ""


def _resolve_data_key_if_needed(ssh_target: str, remote_root: str, arg_passcode: str | None) -> bytes | None:
    meta = fetch_remote_crypto_meta(ssh_target, remote_root)
    if not meta.get("crypto_enabled"):
        return None
    pw = _resolve_passcode(arg_passcode)
    return unlock_remote_data_key(ssh_target, remote_root, pw)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m apps.cloud", description="自动改卷云端远程协作服务与全量同步 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="初始化云端数据目录与双角色口令")
    p_init.add_argument("--root", required=True, help="云端数据根目录")
    p_init.add_argument("--admin-code", default=None)
    p_init.add_argument("--collab-code", default=None)

    p_serve = sub.add_parser("serve", help="启动云端单端口远程协作服务")
    p_serve.add_argument("--root", required=True, help="云端数据根目录")
    p_serve.add_argument("--host", default="0.0.0.0")
    p_serve.add_argument("--port", type=int, default=15498)
    p_serve.add_argument("--lock-ttl", type=int, default=300)

    p_enc = sub.add_parser("enable-crypto", help="在云端启用零知识 ChaCha20-Poly1305 静态加密与双角色信封")
    p_enc.add_argument("--ssh", default="autograde-vps")
    p_enc.add_argument("--remote-root", default="/opt/autograde-data")
    p_enc.add_argument("--app-dir", default="/opt/autograde-app")
    p_enc.add_argument("--admin-code", default=None, help="管理员口令（留空则读取环境变量或交互输入）")
    p_enc.add_argument("--collab-code", default=None, help="协作者口令（留空则读取环境变量或交互输入）")

    p_push = sub.add_parser("push", help="将本机试卷批次或 YOLO 训练库流式增量推送至云服务器")
    p_push.add_argument("--ssh", default="autograde-vps", help="SSH 主机别名（默认 ~/.ssh/config 的 autograde-vps）")
    p_push.add_argument("--remote-root", default="/opt/autograde-data")
    p_push.add_argument("--batch", default=None, help="批次名（位于 batches/<名>）或绝对路径")
    p_push.add_argument("--task", choices=ALL_SYNC_TASKS, default=None)
    p_push.add_argument("--all-tasks", action="store_true", help="一次性同步全部 4 个 YOLO 训练库（m1~m4）")
    p_push.add_argument("--include-choice", action="store_true", help="搭配 --all-tasks 顺带同步 choice 原图与日志（跳过 increments）")
    p_push.add_argument("--work-mode", choices=("grading", "iteration"), default="grading")
    p_push.add_argument("--publish", action="store_true", help="推送后立即向协作者开放")
    p_push.add_argument("--limit", type=int, default=0, help="仅推前 N 张训练图（调试/分批用）")
    p_push.add_argument("--preview-only", action="store_true", help="仅推压缩 WebP 预览而不保留无损原图")
    p_push.add_argument("--workers", type=int, default=4, help="并发 SSH 分块上传路数（默认 4，吃满上行带宽）")
    p_push.add_argument("--passcode", default=None, help="零知识加密模式下用于本地解封密钥的口令")
    p_push.add_argument("--force-names", action="store_true", help="忽略批内命名冲突警告")

    p_pull = sub.add_parser("pull", help="从云端拉取审校日志，或加 --full 一键拉取解密全量 YOLO 数据集")
    p_pull.add_argument("--ssh", default="autograde-vps")
    p_pull.add_argument("--remote-root", default="/opt/autograde-data")
    p_pull.add_argument("--batch", default=None)
    p_pull.add_argument("--task", choices=ALL_SYNC_TASKS, default=None)
    p_pull.add_argument("--all-tasks", action="store_true", help="拉取全部 4 个 YOLO 训练库（m1~m4）")
    p_pull.add_argument("--include-choice", action="store_true", help="搭配 --all-tasks 顺带拉取 choice")
    p_pull.add_argument("--full", action="store_true", help="一键全量拉取原图+元数据并自动本地解密（适合新机器/云显卡）")
    p_pull.add_argument("--dest", default=None, help="自定义本地 data 目录路径（默认本仓库 data/）")
    p_pull.add_argument("--passcode", default=None, help="零知识加密模式下 --full 本地解密用口令")

    p_vlm = sub.add_parser("push-vlm", help="将本机当前 VLM API 配置安全同步到云端 (chmod 600)")
    p_vlm.add_argument("--ssh", default="autograde-vps")
    p_vlm.add_argument("--remote-root", default="/opt/autograde-data")
    p_vlm.add_argument("--profile", default=None, help="指定 VLM 档案 ID（留空用当前默认档案）")

    p_dep = sub.add_parser("deploy", help="仅打包纯代码部署至云服务器并配置 systemd 自启")
    p_dep.add_argument("--ssh", default="autograde-vps")
    p_dep.add_argument("--app-dir", default="/opt/autograde-app")
    p_dep.add_argument("--remote-root", default="/opt/autograde-data")
    p_dep.add_argument("--port", type=int, default=15498)

    args = ap.parse_args(argv)

    if args.cmd == "init":
        store = CloudAuthStore(Path(args.root))
        res = store.ensure_initialized(admin_code=args.admin_code, collab_code=args.collab_code)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "serve":
        srv, _, _, init_info = make_cloud_server(
            Path(args.root),
            host=args.host,
            port=args.port,
            lock_ttl=args.lock_ttl,
        )
        print(f"[autograde-cloud] listening on http://{args.host}:{args.port} (root={Path(args.root).resolve()})", flush=True)
        if init_info.get("created"):
            print(
                f"[autograde-cloud] 首次初始化口令已生成 -> 管理员: {init_info['admin_code']} | 协作者: {init_info['collab_code']}",
                flush=True,
            )
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
        return 0

    if args.cmd == "enable-crypto":
        admin_code = str(args.admin_code or os.environ.get("AUTOGRADE_CLOUD_ADMIN_CODE") or "").strip()
        collab_code = str(args.collab_code or os.environ.get("AUTOGRADE_CLOUD_COLLAB_CODE") or "").strip()
        if not admin_code and sys.stdin.isatty():
            admin_code = getpass.getpass("请输入管理员口令：").strip()
        if not collab_code and sys.stdin.isatty():
            collab_code = getpass.getpass("请输入协作者口令：").strip()
        res = enable_crypto_remote(
            args.ssh,
            args.remote_root,
            admin_code=admin_code,
            collab_code=collab_code,
            app_dir=args.app_dir,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "push":
        tasks: list[str] = []
        if args.all_tasks:
            tasks.extend(ALL_YOLO_TASKS)
            if args.include_choice:
                tasks.append("choice")
        elif args.task:
            tasks.append(args.task)
        if not args.batch and not tasks:
            ap.error("请至少指定 --batch、--task 或 --all-tasks")

        data_key = _resolve_data_key_if_needed(args.ssh, args.remote_root, args.passcode)
        out: dict[str, object] = {"encrypted": bool(data_key is not None)}
        if args.batch:
            bp = Path(args.batch)
            if not bp.is_dir():
                bp = ROOT_DIR / "batches" / args.batch
            out["batch"] = push_batch_remote(
                args.ssh,
                args.remote_root,
                bp,
                work_mode=args.work_mode,
                publish=args.publish,
                allow_collisions=args.force_names,
                data_key=data_key,
            )
        if tasks:
            task_results = {}
            for t in tasks:
                task_results[t] = push_task_remote(
                    args.ssh,
                    args.remote_root,
                    t,
                    publish=args.publish,
                    limit=args.limit,
                    keep_originals=not args.preview_only,
                    data_key=data_key,
                    workers=args.workers,
                    progress_cb=lambda msg: print(msg, file=sys.stderr, flush=True),
                )
            out["tasks" if len(tasks) > 1 else "task"] = task_results if len(tasks) > 1 else task_results[tasks[0]]
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "pull":
        tasks = []
        if args.all_tasks:
            tasks.extend(ALL_YOLO_TASKS)
            if args.include_choice:
                tasks.append("choice")
        elif args.task:
            tasks.append(args.task)
        if not args.batch and not tasks:
            ap.error("请至少指定 --batch、--task 或 --all-tasks")

        data_key = _resolve_data_key_if_needed(args.ssh, args.remote_root, args.passcode) if args.full else None
        local_dest = Path(args.dest).resolve() if args.dest else None
        out = {}
        if args.batch:
            bp = Path(args.batch)
            if not bp.is_dir():
                bp = ROOT_DIR / "batches" / args.batch
            out["batch"] = pull_batch_remote(args.ssh, args.remote_root, bp.name, bp)
        if tasks:
            task_results = {}
            for t in tasks:
                task_results[t] = pull_task_remote(
                    args.ssh,
                    args.remote_root,
                    t,
                    local_data_root=local_dest,
                    full=bool(args.full),
                    data_key=data_key,
                    progress_cb=lambda msg: print(msg, file=sys.stderr, flush=True),
                )
            out["tasks" if len(tasks) > 1 else "task"] = task_results if len(tasks) > 1 else task_results[tasks[0]]
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "push-vlm":
        res = push_vlm_profile_remote(args.ssh, args.remote_root, profile_id=args.profile, root_dir=ROOT_DIR)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "deploy":
        res = deploy_code_remote(
            args.ssh,
            app_dir=args.app_dir,
            remote_root=args.remote_root,
            port=args.port,
            root_dir=ROOT_DIR,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
