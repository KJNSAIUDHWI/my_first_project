# -*- coding: utf-8 -*-
"""云端协作安全鉴权、双口令分角色会话、防爆破限流、开放范围与 VLM 每日预算熔断。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

COOKIE_NAME = "ag_cloud_sess"
DEFAULT_COOKIE_TTL = 7 * 86400
DEFAULT_TASKS = ("m1", "m2", "m3", "m4")
DEFAULT_KDF_ITERS = 20_000
_AUTH_DOMAIN = "ag_auth_v1:"


def _derive_login_token_only(code: str, kdf_salt: str, kdf_iters: int) -> str:
    """仅用于兼容旧明文登录客户端的登录令牌派生（绝不派生 unlock_key）。"""
    n = max(1_000, int(kdf_iters or DEFAULT_KDF_ITERS))
    return hashlib.pbkdf2_hmac("sha256", code.encode("utf-8"), f"{_AUTH_DOMAIN}{kdf_salt}".encode("utf-8"), n, dklen=32).hex()


def _atomic_write_json(path: Path, data: dict[str, Any], *, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}")
    raw = json.dumps(data, ensure_ascii=False, indent=2)
    tmp.write_text(raw, encoding="utf-8")
    if private and os.name != "nt":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    os.replace(tmp, path)
    if private and os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _read_json(path: Path, default: dict[str, Any] | None = None) -> dict[str, Any]:
    if not path.is_file():
        return dict(default or {})
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else dict(default or {})
    except Exception:
        return dict(default or {})


def _hash_code(code: str, salt: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", code.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return dk.hex()


_SAFE_SCOPE_SEG_RE = re.compile(r"^[^/\\@:\x00.][^/\\@:\x00]{0,80}$")
_SAFE_ASSIGN_ID_RE = re.compile(r"^asg_[0-9a-f]{6,16}$")


def normalize_index_range(range_start: Any = None, range_end: Any = None) -> tuple[int | None, int | None]:
    """校验并归一化 1-based 闭区间序号范围；两端皆空返回 (None, None)。"""
    def _parse(v: Any, label: str) -> int | None:
        if v is None or v == "":
            return None
        try:
            n = int(v)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label}必须为正整数") from exc
        if n <= 0:
            if n == 0:
                return None
            raise ValueError(f"{label}必须大于等于 1")
        return n

    s = _parse(range_start, "起始序号")
    e = _parse(range_end, "结束序号")
    if s is not None and e is not None and s > e:
        raise ValueError("起始序号不能大于结束序号")
    return s, e


def parse_assignment_target(target_id: str) -> str:
    """解析 'asg:<assignment_id>' 形式的独立派发挂载标识，合法时返回 assignment_id。"""
    raw = str(target_id or "").strip()
    if not raw.startswith("asg:"):
        return ""
    aid = raw[4:].strip()
    return aid if _SAFE_ASSIGN_ID_RE.match(aid) else ""


def parse_task_target_full(target_id: str) -> tuple[str, str, str]:
    """解析训练集任务目标：支持整库 'm1'、批次切片 'm1@B003' 或批次×学科切片 'm1@B003:政治'。"""
    raw = str(target_id or "").strip()
    if not raw:
        return "", "", ""
    if "@" in raw:
        stage, rest = raw.split("@", 1)
        stage = stage.strip()
        rest = rest.strip()
        if stage not in DEFAULT_TASKS or not rest:
            return "", "", ""
        if ":" in rest:
            batch, subject = rest.split(":", 1)
            batch = batch.strip()
            subject = subject.strip()
            if (
                not batch
                or not subject
                or ":" in subject
                or ".." in batch
                or ".." in subject
                or not _SAFE_SCOPE_SEG_RE.match(batch)
                or not _SAFE_SCOPE_SEG_RE.match(subject)
            ):
                return "", "", ""
            return stage, batch, subject
        if ".." in rest or not _SAFE_SCOPE_SEG_RE.match(rest):
            return "", "", ""
        return stage, rest, ""
    if raw not in DEFAULT_TASKS:
        return "", "", ""
    return raw, "", ""


def parse_task_target(target_id: str) -> tuple[str, str]:
    """兼容旧两元组接口：返回 `(stage, scope)`，其中 scope 为 '' / 'B003' / 'B003:政治'。"""
    stage, batch, subject = parse_task_target_full(target_id)
    if not stage:
        return "", ""
    if batch and subject:
        return stage, f"{batch}:{subject}"
    return stage, batch


def is_valid_task_target(target_id: str) -> bool:
    stage, _ = parse_task_target(target_id)
    return bool(stage)


def _scope_key(kind: str, target_id: str) -> str:
    k = str(kind or "").strip()
    tid = str(target_id or "").strip()
    if k not in ("batch", "task") or not tid:
        raise ValueError("任务类型或标识无效")
    if k == "task" and not is_valid_task_target(tid):
        raise ValueError("仅支持 M1~M4 训练集任务或其试卷批次切片")
    return f"{k}:{tid}"


def _verify_code(code: str, salt: str, expected_hex: str) -> bool:
    if not code or not salt or not expected_hex:
        return False
    got = _hash_code(code, salt)
    return hmac.compare_digest(got, expected_hex)


def generate_human_code(length: int = 8) -> str:
    """生成易读防混淆口令（去掉 0/O/1/I/l）。"""
    alphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
    return "".join(secrets.choice(alphabet) for _ in range(max(6, int(length))))


def mask_api_key(key: str) -> str:
    s = str(key or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}****{s[-4:]}"


class LoginRateLimiter:
    """按 IP 滑动窗口防口令爆破：连续失败 max_attempts 次锁定 lock_seconds 秒。"""

    def __init__(self, max_attempts: int = 5, window_seconds: int = 300, lock_seconds: int = 300):
        self.max_attempts = max(1, int(max_attempts))
        self.window_seconds = max(10, int(window_seconds))
        self.lock_seconds = max(10, int(lock_seconds))
        self._lock = threading.Lock()
        self._fails: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}

    def check(self, ip: str, *, now: float | None = None) -> tuple[bool, int]:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            until = self._locked_until.get(ip, 0.0)
            if until > ts:
                return False, max(1, int(until - ts + 0.999))
            if ip in self._locked_until and until <= ts:
                self._locked_until.pop(ip, None)
            return True, 0

    def record_failure(self, ip: str, *, now: float | None = None) -> tuple[int, int]:
        """返回 (剩余尝试次数, 锁定秒数)。"""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            cutoff = ts - self.window_seconds
            hist = [t for t in self._fails.get(ip, []) if t >= cutoff]
            hist.append(ts)
            self._fails[ip] = hist
            if len(hist) >= self.max_attempts:
                self._locked_until[ip] = ts + self.lock_seconds
                self._fails.pop(ip, None)
                return 0, self.lock_seconds
            return max(0, self.max_attempts - len(hist)), 0

    def record_success(self, ip: str) -> None:
        with self._lock:
            self._fails.pop(ip, None)
            self._locked_until.pop(ip, None)


class CloudAuthStore:
    """管理云端双口令配置、HMAC 会话签发/验签、开放任务权限与 VLM 预算熔断。"""

    def __init__(self, cloud_root: Path):
        self.root = Path(cloud_root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "cloud_config.json"
        self.state_path = self.root / "cloud_state.json"
        self.vlm_path = self.root / "cloud_vlm.json"
        self._lock = threading.RLock()
        self.limiter = LoginRateLimiter()

    def ensure_initialized(
        self,
        *,
        admin_code: str | None = None,
        collab_code: str | None = None,
    ) -> dict[str, Any]:
        """确保云端配置与状态文件存在；首次初始化时返回明文初始口令以便展示一次。"""
        with self._lock:
            created = False
            initial_admin = None
            initial_collab = None
            cfg = _read_json(self.config_path)
            has_zk_auth = bool(cfg.get("crypto_enabled") and cfg.get("admin_token_hash") and cfg.get("admin_envelope"))
            has_legacy_auth = bool(cfg.get("admin_hash"))
            if not cfg.get("secret_key") or not (has_zk_auth or has_legacy_auth):
                created = True
                initial_admin = (admin_code or "").strip() or generate_human_code(10)
                initial_collab = (collab_code or "").strip() or generate_human_code(6)
                admin_salt = secrets.token_hex(16)
                collab_salt = secrets.token_hex(16)
                cfg = {
                    "version": 1,
                    "secret_key": secrets.token_hex(32),
                    "cookie_ttl_sec": DEFAULT_COOKIE_TTL,
                    "admin_salt": admin_salt,
                    "admin_hash": _hash_code(initial_admin, admin_salt),
                    "admin_epoch": 1,
                    "collab_salt": collab_salt,
                    "collab_hash": _hash_code(initial_collab, collab_salt),
                    "collab_epoch": 1,
                    "collab_hint": f"{initial_collab[:2]}****",
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                }
                _atomic_write_json(self.config_path, cfg, private=True)
            else:
                changed = False
                if has_zk_auth and (admin_code or collab_code):
                    raise ValueError("已启用零知识加密模式，禁止通过明文 init 覆盖口令，请在后台或使用零知识轮换接口修改")
                if admin_code and admin_code.strip():
                    salt = secrets.token_hex(16)
                    cfg["admin_salt"] = salt
                    cfg["admin_hash"] = _hash_code(admin_code.strip(), salt)
                    cfg["admin_epoch"] = int(cfg.get("admin_epoch") or 1) + 1
                    initial_admin = admin_code.strip()
                    changed = True
                if collab_code and collab_code.strip():
                    salt = secrets.token_hex(16)
                    cfg["collab_salt"] = salt
                    cfg["collab_hash"] = _hash_code(collab_code.strip(), salt)
                    cfg["collab_epoch"] = int(cfg.get("collab_epoch") or 1) + 1
                    cfg["collab_hint"] = f"{collab_code.strip()[:2]}****"
                    initial_collab = collab_code.strip()
                    changed = True
                if changed:
                    cfg["updated_at"] = datetime.now().isoformat(timespec="seconds")
                    _atomic_write_json(self.config_path, cfg, private=True)

            if not self.state_path.is_file():
                state = {
                    "version": 1,
                    "published_batches": [],
                    "published_tasks": [],
                    "vlm_policy": {
                        "enabled": True,
                        "allow_collab": True,
                        "daily_budget_cny": 15.0,
                        "daily_max_calls": 500,
                    },
                    "vlm_usage": {},
                }
                _atomic_write_json(self.state_path, state)
            return {
                "created": created,
                "admin_code": initial_admin,
                "collab_code": initial_collab,
            }

    def _load_cfg(self) -> dict[str, Any]:
        with self._lock:
            cfg = _read_json(self.config_path)
            if not cfg.get("secret_key"):
                self.ensure_initialized()
                cfg = _read_json(self.config_path)
            return cfg

    def load_state(self) -> dict[str, Any]:
        with self._lock:
            st = _read_json(self.state_path)
            st.setdefault("published_batches", [])
            st.setdefault("published_tasks", [])
            pol = st.setdefault("vlm_policy", {})
            pol.setdefault("enabled", True)
            pol.setdefault("allow_collab", True)
            pol.setdefault("daily_budget_cny", 15.0)
            pol.setdefault("daily_max_calls", 500)
            st.setdefault("vlm_usage", {})
            return st

    def save_state(self, state: dict[str, Any]) -> None:
        with self._lock:
            _atomic_write_json(self.state_path, state)

    def is_crypto_enabled(self) -> bool:
        cfg = self._load_cfg()
        return bool(cfg.get("crypto_enabled") and cfg.get("kdf_salt") and cfg.get("admin_envelope"))

    def public_kdf_params(self) -> dict[str, Any]:
        """公开的非机密 KDF 参数，供浏览器与 CLI 在登录前于本地派生 login_token 与 unlock_key。"""
        cfg = self._load_cfg()
        enabled = bool(cfg.get("crypto_enabled") and cfg.get("kdf_salt") and cfg.get("admin_envelope"))
        return {
            "crypto_enabled": enabled,
            "kdf_salt": str(cfg.get("kdf_salt") or "") if enabled else "",
            "kdf_iters": int(cfg.get("kdf_iters") or DEFAULT_KDF_ITERS) if enabled else 0,
        }

    def configure_zero_knowledge(
        self,
        *,
        kdf_salt: str,
        kdf_iters: int,
        admin_login_token: str,
        admin_envelope: str,
        collab_login_token: str,
        collab_envelope: str,
        collab_hint: str = "",
        bump_epochs: bool = True,
    ) -> dict[str, Any]:
        """启用零知识端侧加密模式：服务端仅存 login_token 的 PBKDF2 二次哈希与密钥信封，不接触明文口令与 data_key。"""
        if not kdf_salt or not admin_login_token or not admin_envelope or not collab_login_token or not collab_envelope:
            raise ValueError("零知识加密配置参数不完整")
        with self._lock:
            cfg = self._load_cfg()
            a_salt = secrets.token_hex(16)
            c_salt = secrets.token_hex(16)
            cfg["crypto_enabled"] = True
            cfg["kdf_salt"] = str(kdf_salt)
            cfg["kdf_iters"] = max(1_000, int(kdf_iters or DEFAULT_KDF_ITERS))
            cfg["admin_token_salt"] = a_salt
            cfg["admin_token_hash"] = _hash_code(str(admin_login_token).strip(), a_salt)
            cfg["admin_envelope"] = str(admin_envelope).strip()
            cfg["collab_token_salt"] = c_salt
            cfg["collab_token_hash"] = _hash_code(str(collab_login_token).strip(), c_salt)
            cfg["collab_envelope"] = str(collab_envelope).strip()
            if collab_hint:
                cfg["collab_hint"] = str(collab_hint)[:16]
            # 清除旧明文口令哈希与旧任务专属口令（因 data_key 已更新，旧信封不可复用）
            cfg["admin_hash"] = ""
            cfg["collab_hash"] = ""
            cfg["task_codes"] = {}
            cfg["assignments"] = {}
            if bump_epochs:
                cfg["admin_epoch"] = int(cfg.get("admin_epoch") or 1) + 1
                cfg["collab_epoch"] = int(cfg.get("collab_epoch") or 1) + 1
            cfg["updated_at"] = datetime.now().isoformat(timespec="seconds")
            _atomic_write_json(self.config_path, cfg, private=True)
            return {
                "ok": True,
                "crypto_enabled": True,
                "kdf_iters": cfg["kdf_iters"],
                "admin_epoch": cfg["admin_epoch"],
                "collab_epoch": cfg["collab_epoch"],
            }

    def get_envelope(self, role: str) -> str:
        if role not in ("admin", "collab"):
            return ""
        cfg = self._load_cfg()
        return str(cfg.get(f"{role}_envelope") or "")

    def _token_collides_locked(self, cfg: dict[str, Any], token: str, *, ignore_key: str = "") -> bool:
        if ignore_key != "role:admin" and _verify_code(token, cfg.get("admin_token_salt", ""), cfg.get("admin_token_hash", "")):
            return True
        if ignore_key != "role:collab" and _verify_code(token, cfg.get("collab_token_salt", ""), cfg.get("collab_token_hash", "")):
            return True
        for sk, tc in (cfg.get("task_codes") or {}).items():
            if ignore_key == f"scope:{sk}" or not isinstance(tc, dict) or not tc.get("enabled"):
                continue
            if _verify_code(token, str(tc.get("token_salt") or ""), str(tc.get("token_hash") or "")):
                return True
        for aid, asg in (cfg.get("assignments") or {}).items():
            if ignore_key == f"assign:{aid}" or not isinstance(asg, dict) or not asg.get("enabled"):
                continue
            if _verify_code(token, str(asg.get("token_salt") or ""), str(asg.get("token_hash") or "")):
                return True
        return False

    def _code_collides_locked(self, cfg: dict[str, Any], code_val: str, *, ignore_key: str = "") -> bool:
        if ignore_key != "role:admin" and _verify_code(code_val, cfg.get("admin_salt", ""), cfg.get("admin_hash", "")):
            return True
        if ignore_key != "role:collab" and _verify_code(code_val, cfg.get("collab_salt", ""), cfg.get("collab_hash", "")):
            return True
        for sk, tc in (cfg.get("task_codes") or {}).items():
            if ignore_key == f"scope:{sk}" or not isinstance(tc, dict) or not tc.get("enabled"):
                continue
            if _verify_code(code_val, str(tc.get("code_salt") or ""), str(tc.get("code_hash") or "")):
                return True
        for aid, asg in (cfg.get("assignments") or {}).items():
            if ignore_key == f"assign:{aid}" or not isinstance(asg, dict) or not asg.get("enabled"):
                continue
            if _verify_code(code_val, str(asg.get("code_salt") or ""), str(asg.get("code_hash") or "")):
                return True
        return False

    def list_task_codes_meta(self) -> dict[str, dict[str, Any]]:
        cfg = self._load_cfg()
        out: dict[str, dict[str, Any]] = {}
        for sk, tc in (cfg.get("task_codes") or {}).items():
            if not isinstance(tc, dict):
                continue
            out[sk] = {
                "kind": str(tc.get("kind") or ""),
                "id": str(tc.get("target_id") or ""),
                "enabled": bool(tc.get("enabled")),
                "epoch": int(tc.get("epoch") or 1),
                "hint": str(tc.get("hint") or ""),
                "updated_at": str(tc.get("updated_at") or ""),
            }
        return out

    def set_task_code_zk(
        self,
        kind: str,
        target_id: str,
        *,
        login_token: str,
        envelope: str,
        hint: str = "",
    ) -> dict[str, Any]:
        """零知识模式设置/轮换单个任务的专属直达口令（仅存 token 哈希与密钥信封）。"""
        sk = _scope_key(kind, target_id)
        tok = str(login_token or "").strip()
        env = str(envelope or "").strip()
        if len(tok) < 32 or len(env) < 40:
            raise ValueError("任务口令零知识载荷不完整")
        with self._lock:
            cfg = self._load_cfg()
            if not cfg.get("crypto_enabled"):
                raise ValueError("当前未启用零知识加密模式")
            if self._token_collides_locked(cfg, tok, ignore_key=f"scope:{sk}"):
                raise ValueError("该任务口令与现有其他口令冲突，请更换一个口令")
            tmap = cfg.setdefault("task_codes", {})
            prev = tmap.get(sk) if isinstance(tmap.get(sk), dict) else {}
            epoch = int(prev.get("epoch") or 0) + 1
            salt = secrets.token_hex(16)
            now = datetime.now().isoformat(timespec="seconds")
            tmap[sk] = {
                "kind": kind,
                "target_id": target_id,
                "enabled": True,
                "epoch": epoch,
                "hint": str(hint or "")[:16],
                "token_salt": salt,
                "token_hash": _hash_code(tok, salt),
                "envelope": env,
                "updated_at": now,
            }
            cfg["updated_at"] = now
            _atomic_write_json(self.config_path, cfg, private=True)
            return {
                "ok": True,
                "kind": kind,
                "id": target_id,
                "enabled": True,
                "epoch": epoch,
                "hint": str(hint or "")[:16],
                "updated_at": now,
                "crypto_enabled": True,
            }

    def set_task_code(self, kind: str, target_id: str, new_code: str | None = None) -> dict[str, Any]:
        """明文兼容模式设置/轮换单个任务的专属直达口令。"""
        sk = _scope_key(kind, target_id)
        code_val = str(new_code or "").strip() or generate_human_code(6)
        if len(code_val) < 4:
            raise ValueError("口令长度至少 4 位")
        with self._lock:
            cfg = self._load_cfg()
            if self._code_collides_locked(cfg, code_val, ignore_key=f"scope:{sk}"):
                raise ValueError("该任务口令与现有其他口令冲突，请更换一个口令")
            tmap = cfg.setdefault("task_codes", {})
            prev = tmap.get(sk) if isinstance(tmap.get(sk), dict) else {}
            epoch = int(prev.get("epoch") or 0) + 1
            salt = secrets.token_hex(16)
            now = datetime.now().isoformat(timespec="seconds")
            hint = f"{code_val[:2]}****"
            tmap[sk] = {
                "kind": kind,
                "target_id": target_id,
                "enabled": True,
                "epoch": epoch,
                "hint": hint,
                "code_salt": salt,
                "code_hash": _hash_code(code_val, salt),
                "updated_at": now,
            }
            cfg["updated_at"] = now
            _atomic_write_json(self.config_path, cfg, private=True)
            return {
                "ok": True,
                "kind": kind,
                "id": target_id,
                "new_code": code_val,
                "enabled": True,
                "epoch": epoch,
                "hint": hint,
                "updated_at": now,
            }

    def revoke_task_code(self, kind: str, target_id: str) -> dict[str, Any]:
        """停用并立即吊销单个任务的专属口令（已登录该任务的协作者会话立即失效）。"""
        sk = _scope_key(kind, target_id)
        with self._lock:
            cfg = self._load_cfg()
            tmap = cfg.setdefault("task_codes", {})
            prev = tmap.get(sk) if isinstance(tmap.get(sk), dict) else {}
            epoch = int(prev.get("epoch") or 0) + 1
            now = datetime.now().isoformat(timespec="seconds")
            tmap[sk] = {
                "kind": kind,
                "target_id": target_id,
                "enabled": False,
                "epoch": epoch,
                "hint": "",
                "updated_at": now,
            }
            cfg["updated_at"] = now
            _atomic_write_json(self.config_path, cfg, private=True)
            return {
                "ok": True,
                "kind": kind,
                "id": target_id,
                "enabled": False,
                "epoch": epoch,
                "updated_at": now,
            }

    # -------- 独立派发工单（支持同批次多人独立口令、编号区间与署名备注） --------
    @staticmethod
    def _public_assignment_record(aid: str, rec: dict[str, Any]) -> dict[str, Any]:
        rs = rec.get("range_start")
        re_ = rec.get("range_end")
        return {
            "id": aid,
            "kind": str(rec.get("kind") or "task"),
            "target_id": str(rec.get("target_id") or ""),
            "range_start": int(rs) if rs else None,
            "range_end": int(re_) if re_ else None,
            "assignee": str(rec.get("assignee") or ""),
            "note": str(rec.get("note") or ""),
            "enabled": bool(rec.get("enabled")),
            "epoch": int(rec.get("epoch") or 1),
            "hint": str(rec.get("hint") or ""),
            "created_at": str(rec.get("created_at") or ""),
            "updated_at": str(rec.get("updated_at") or ""),
        }

    def get_assignment(self, aid: str) -> dict[str, Any] | None:
        clean = str(aid or "").strip()
        if not clean or not _SAFE_ASSIGN_ID_RE.match(clean):
            return None
        cfg = self._load_cfg()
        rec = (cfg.get("assignments") or {}).get(clean)
        if not isinstance(rec, dict):
            return None
        return self._public_assignment_record(clean, rec)

    def list_assignments_meta(self, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        cfg = self._load_cfg()
        out: list[dict[str, Any]] = []
        for aid, rec in (cfg.get("assignments") or {}).items():
            if not isinstance(rec, dict):
                continue
            if not include_disabled and not rec.get("enabled"):
                continue
            out.append(self._public_assignment_record(aid, rec))
        out.sort(key=lambda x: (x.get("created_at") or "", x.get("id") or ""), reverse=True)
        return out

    def create_assignment_zk(
        self,
        kind: str,
        target_id: str,
        *,
        login_token: str,
        envelope: str,
        hint: str = "",
        range_start: Any = None,
        range_end: Any = None,
        assignee: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        _scope_key(kind, target_id)
        rs, re_ = normalize_index_range(range_start, range_end)
        if kind != "task":
            rs, re_ = None, None
        tok = str(login_token or "").strip()
        env = str(envelope or "").strip()
        if len(tok) < 32 or len(env) < 40:
            raise ValueError("任务口令零知识载荷不完整")
        clean_assignee = str(assignee or "").strip()[:24]
        clean_note = str(note or "").strip()[:80]
        with self._lock:
            cfg = self._load_cfg()
            if not cfg.get("crypto_enabled"):
                raise ValueError("当前未启用零知识加密模式")
            if self._token_collides_locked(cfg, tok):
                raise ValueError("该任务口令与现有其他口令冲突，请更换一个口令")
            amap = cfg.setdefault("assignments", {})
            aid = f"asg_{secrets.token_hex(4)}"
            while aid in amap:
                aid = f"asg_{secrets.token_hex(4)}"
            salt = secrets.token_hex(16)
            now = datetime.now().isoformat(timespec="seconds")
            amap[aid] = {
                "kind": kind,
                "target_id": target_id,
                "range_start": rs,
                "range_end": re_,
                "assignee": clean_assignee,
                "note": clean_note,
                "enabled": True,
                "epoch": 1,
                "hint": str(hint or "")[:16],
                "token_salt": salt,
                "token_hash": _hash_code(tok, salt),
                "envelope": env,
                "created_at": now,
                "updated_at": now,
            }
            cfg["updated_at"] = now
            _atomic_write_json(self.config_path, cfg, private=True)
            out = self._public_assignment_record(aid, amap[aid])
            out["ok"] = True
            out["crypto_enabled"] = True
            return out

    def create_assignment(
        self,
        kind: str,
        target_id: str,
        *,
        new_code: str | None = None,
        range_start: Any = None,
        range_end: Any = None,
        assignee: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        _scope_key(kind, target_id)
        rs, re_ = normalize_index_range(range_start, range_end)
        if kind != "task":
            rs, re_ = None, None
        code_val = str(new_code or "").strip() or generate_human_code(6)
        if len(code_val) < 4:
            raise ValueError("口令长度至少 4 位")
        clean_assignee = str(assignee or "").strip()[:24]
        clean_note = str(note or "").strip()[:80]
        with self._lock:
            cfg = self._load_cfg()
            if self._code_collides_locked(cfg, code_val):
                raise ValueError("该任务口令与现有其他口令冲突，请更换一个口令")
            amap = cfg.setdefault("assignments", {})
            aid = f"asg_{secrets.token_hex(4)}"
            while aid in amap:
                aid = f"asg_{secrets.token_hex(4)}"
            salt = secrets.token_hex(16)
            now = datetime.now().isoformat(timespec="seconds")
            hint = f"{code_val[:2]}****"
            amap[aid] = {
                "kind": kind,
                "target_id": target_id,
                "range_start": rs,
                "range_end": re_,
                "assignee": clean_assignee,
                "note": clean_note,
                "enabled": True,
                "epoch": 1,
                "hint": hint,
                "code_salt": salt,
                "code_hash": _hash_code(code_val, salt),
                "created_at": now,
                "updated_at": now,
            }
            cfg["updated_at"] = now
            _atomic_write_json(self.config_path, cfg, private=True)
            out = self._public_assignment_record(aid, amap[aid])
            out["ok"] = True
            out["new_code"] = code_val
            return out

    def rotate_assignment_code_zk(
        self,
        aid: str,
        *,
        login_token: str,
        envelope: str,
        hint: str = "",
    ) -> dict[str, Any]:
        clean = str(aid or "").strip()
        tok = str(login_token or "").strip()
        env = str(envelope or "").strip()
        if len(tok) < 32 or len(env) < 40:
            raise ValueError("任务口令零知识载荷不完整")
        with self._lock:
            cfg = self._load_cfg()
            if not cfg.get("crypto_enabled"):
                raise ValueError("当前未启用零知识加密模式")
            amap = cfg.get("assignments") or {}
            rec = amap.get(clean)
            if not isinstance(rec, dict) or not rec.get("enabled"):
                raise ValueError("派发任务不存在或已停止")
            if self._token_collides_locked(cfg, tok, ignore_key=f"assign:{clean}"):
                raise ValueError("新口令与现有其他口令冲突，请更换一个口令")
            salt = secrets.token_hex(16)
            now = datetime.now().isoformat(timespec="seconds")
            rec["epoch"] = int(rec.get("epoch") or 1) + 1
            rec["hint"] = str(hint or "")[:16]
            rec["token_salt"] = salt
            rec["token_hash"] = _hash_code(tok, salt)
            rec["envelope"] = env
            rec["updated_at"] = now
            cfg["updated_at"] = now
            _atomic_write_json(self.config_path, cfg, private=True)
            out = self._public_assignment_record(clean, rec)
            out["ok"] = True
            out["crypto_enabled"] = True
            return out

    def rotate_assignment_code(self, aid: str, new_code: str | None = None) -> dict[str, Any]:
        clean = str(aid or "").strip()
        code_val = str(new_code or "").strip() or generate_human_code(6)
        if len(code_val) < 4:
            raise ValueError("口令长度至少 4 位")
        with self._lock:
            cfg = self._load_cfg()
            amap = cfg.get("assignments") or {}
            rec = amap.get(clean)
            if not isinstance(rec, dict) or not rec.get("enabled"):
                raise ValueError("派发任务不存在或已停止")
            if self._code_collides_locked(cfg, code_val, ignore_key=f"assign:{clean}"):
                raise ValueError("新口令与现有其他口令冲突，请更换一个口令")
            salt = secrets.token_hex(16)
            now = datetime.now().isoformat(timespec="seconds")
            hint = f"{code_val[:2]}****"
            rec["epoch"] = int(rec.get("epoch") or 1) + 1
            rec["hint"] = hint
            rec["code_salt"] = salt
            rec["code_hash"] = _hash_code(code_val, salt)
            rec["updated_at"] = now
            cfg["updated_at"] = now
            _atomic_write_json(self.config_path, cfg, private=True)
            out = self._public_assignment_record(clean, rec)
            out["ok"] = True
            out["new_code"] = code_val
            return out

    def revoke_assignment(self, aid: str) -> dict[str, Any]:
        clean = str(aid or "").strip()
        with self._lock:
            cfg = self._load_cfg()
            amap = cfg.setdefault("assignments", {})
            rec = amap.get(clean)
            if not isinstance(rec, dict):
                raise ValueError("派发任务不存在")
            now = datetime.now().isoformat(timespec="seconds")
            rec["enabled"] = False
            rec["epoch"] = int(rec.get("epoch") or 1) + 1
            rec["hint"] = ""
            rec.pop("token_hash", None)
            rec.pop("token_salt", None)
            rec.pop("envelope", None)
            rec.pop("code_hash", None)
            rec.pop("code_salt", None)
            rec["updated_at"] = now
            cfg["updated_at"] = now
            _atomic_write_json(self.config_path, cfg, private=True)
            return {
                "ok": True,
                "id": clean,
                "enabled": False,
                "epoch": rec["epoch"],
                "updated_at": now,
            }

    # -------- 登录与 HMAC 会话 --------
    def authenticate_token(
        self,
        login_token: str,
        *,
        client_ip: str = "127.0.0.1",
    ) -> dict[str, Any]:
        """零知识口令令牌校验：服务端永不接触明文口令。"""
        ok_limit, wait_sec = self.limiter.check(client_ip)
        if not ok_limit:
            return {"ok": False, "code": 429, "error": f"尝试次数过多，请 {wait_sec} 秒后再试", "retry_after": wait_sec}

        tok = str(login_token or "").strip()
        if not tok:
            return {"ok": False, "code": 400, "error": "请输入访问口令"}

        cfg = self._load_cfg()
        role = ""
        epoch = 1
        scope_kind = ""
        scope_id = ""
        envelope = ""
        assignee = ""
        if _verify_code(tok, cfg.get("admin_token_salt", ""), cfg.get("admin_token_hash", "")):
            role = "admin"
            epoch = int(cfg.get("admin_epoch") or 1)
            envelope = str(cfg.get("admin_envelope") or "")
        elif _verify_code(tok, cfg.get("collab_token_salt", ""), cfg.get("collab_token_hash", "")):
            role = "collab"
            epoch = int(cfg.get("collab_epoch") or 1)
            envelope = str(cfg.get("collab_envelope") or "")
        else:
            for tc in (cfg.get("task_codes") or {}).values():
                if not isinstance(tc, dict) or not tc.get("enabled"):
                    continue
                if _verify_code(tok, str(tc.get("token_salt") or ""), str(tc.get("token_hash") or "")):
                    role = "collab"
                    scope_kind = str(tc.get("kind") or "")
                    scope_id = str(tc.get("target_id") or "")
                    epoch = int(tc.get("epoch") or 1)
                    envelope = str(tc.get("envelope") or "")
                    break
            if not role:
                for aid, asg in (cfg.get("assignments") or {}).items():
                    if not isinstance(asg, dict) or not asg.get("enabled"):
                        continue
                    if _verify_code(tok, str(asg.get("token_salt") or ""), str(asg.get("token_hash") or "")):
                        role = "collab"
                        scope_kind = "assign"
                        scope_id = str(aid)
                        epoch = int(asg.get("epoch") or 1)
                        envelope = str(asg.get("envelope") or "")
                        assignee = str(asg.get("assignee") or "")
                        break

        if not role:
            rem, lock_s = self.limiter.record_failure(client_ip)
            if lock_s > 0:
                return {"ok": False, "code": 429, "error": f"口令错误次数过多，已暂时锁定 {lock_s} 秒", "retry_after": lock_s}
            return {"ok": False, "code": 401, "error": f"访问口令无效（剩余 {rem} 次尝试）"}

        self.limiter.record_success(client_ip)
        return {
            "ok": True,
            "role": role,
            "scope_kind": scope_kind,
            "scope_id": scope_id,
            "epoch": epoch,
            "assignee": assignee,
            "crypto_enabled": True,
            "key_envelope": envelope,
        }

    def authenticate(self, code: str, *, client_ip: str = "127.0.0.1") -> dict[str, Any]:
        ok_limit, wait_sec = self.limiter.check(client_ip)
        if not ok_limit:
            return {"ok": False, "code": 429, "error": f"尝试次数过多，请 {wait_sec} 秒后再试", "retry_after": wait_sec}

        raw = str(code or "").strip()
        if not raw:
            return {"ok": False, "code": 400, "error": "请输入访问口令"}

        cfg = self._load_cfg()
        if cfg.get("crypto_enabled") and cfg.get("kdf_salt") and cfg.get("admin_token_hash"):
            tok = _derive_login_token_only(raw, str(cfg.get("kdf_salt") or ""), int(cfg.get("kdf_iters") or DEFAULT_KDF_ITERS))
            return self.authenticate_token(tok, client_ip=client_ip)

        role = ""
        epoch = 1
        scope_kind = ""
        scope_id = ""
        assignee = ""
        if _verify_code(raw, cfg.get("admin_salt", ""), cfg.get("admin_hash", "")):
            role = "admin"
            epoch = int(cfg.get("admin_epoch") or 1)
        elif _verify_code(raw, cfg.get("collab_salt", ""), cfg.get("collab_hash", "")):
            role = "collab"
            epoch = int(cfg.get("collab_epoch") or 1)
        else:
            for tc in (cfg.get("task_codes") or {}).values():
                if not isinstance(tc, dict) or not tc.get("enabled"):
                    continue
                if _verify_code(raw, str(tc.get("code_salt") or ""), str(tc.get("code_hash") or "")):
                    role = "collab"
                    scope_kind = str(tc.get("kind") or "")
                    scope_id = str(tc.get("target_id") or "")
                    epoch = int(tc.get("epoch") or 1)
                    break
            if not role:
                for aid, asg in (cfg.get("assignments") or {}).items():
                    if not isinstance(asg, dict) or not asg.get("enabled"):
                        continue
                    if _verify_code(raw, str(asg.get("code_salt") or ""), str(asg.get("code_hash") or "")):
                        role = "collab"
                        scope_kind = "assign"
                        scope_id = str(aid)
                        epoch = int(asg.get("epoch") or 1)
                        assignee = str(asg.get("assignee") or "")
                        break

        if not role:
            rem, lock_s = self.limiter.record_failure(client_ip)
            if lock_s > 0:
                return {"ok": False, "code": 429, "error": f"口令错误次数过多，已暂时锁定 {lock_s} 秒", "retry_after": lock_s}
            return {"ok": False, "code": 401, "error": f"访问口令无效（剩余 {rem} 次尝试）"}

        self.limiter.record_success(client_ip)
        return {
            "ok": True,
            "role": role,
            "scope_kind": scope_kind,
            "scope_id": scope_id,
            "epoch": epoch,
            "assignee": assignee,
            "crypto_enabled": False,
        }

    def issue_session_token(
        self,
        role: str,
        nickname: str = "",
        *,
        scope_kind: str = "",
        scope_id: str = "",
    ) -> str:
        cfg = self._load_cfg()
        sk = str(scope_kind or "").strip()
        si = str(scope_id or "").strip()
        if role == "collab" and sk == "assign" and si:
            asg = (cfg.get("assignments") or {}).get(si) or {}
            epoch = int(asg.get("epoch") or 1)
        elif role == "collab" and sk in ("batch", "task") and si:
            tc = (cfg.get("task_codes") or {}).get(f"{sk}:{si}") or {}
            epoch = int(tc.get("epoch") or 1)
        else:
            sk, si = "", ""
            epoch = int(cfg.get("admin_epoch" if role == "admin" else "collab_epoch") or 1)
        ttl = int(cfg.get("cookie_ttl_sec") or DEFAULT_COOKIE_TTL)
        clean_nick = str(nickname or "").strip()[:24] or ("管理员" if role == "admin" else "协作者")
        payload: dict[str, Any] = {
            "r": role,
            "e": epoch,
            "n": clean_nick,
            "exp": int(time.time()) + ttl,
            "sid": secrets.token_hex(8),
        }
        if sk and si:
            payload["sk"] = sk
            payload["si"] = si
        raw = base64.urlsafe_b64encode(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode("ascii")
        sig = hmac.new(cfg["secret_key"].encode("utf-8"), raw.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{raw}.{sig}"

    def verify_session_token(self, token: str) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        try:
            raw, sig = token.rsplit(".", 1)
            cfg = self._load_cfg()
            expected = hmac.new(cfg["secret_key"].encode("utf-8"), raw.encode("ascii"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expected):
                return None
            padded = raw + "=" * (-len(raw) % 4)
            payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            if not isinstance(payload, dict):
                return None
            if int(payload.get("exp") or 0) < int(time.time()):
                return None
            role = str(payload.get("r") or "")
            if role not in ("admin", "collab"):
                return None
            sk = str(payload.get("sk") or "").strip()
            si = str(payload.get("si") or "").strip()
            if role == "collab" and sk:
                if sk == "assign":
                    if not si:
                        return None
                    asg = (cfg.get("assignments") or {}).get(si)
                    if not isinstance(asg, dict) or not asg.get("enabled"):
                        return None
                    cur_epoch = int(asg.get("epoch") or 1)
                elif sk in ("batch", "task") and si:
                    tc = (cfg.get("task_codes") or {}).get(f"{sk}:{si}")
                    if not isinstance(tc, dict) or not tc.get("enabled"):
                        return None
                    cur_epoch = int(tc.get("epoch") or 1)
                else:
                    return None
            else:
                sk, si = "", ""
                cur_epoch = int(cfg.get("admin_epoch" if role == "admin" else "collab_epoch") or 1)
            if int(payload.get("e") or 0) != cur_epoch:
                return None
            return {
                "role": role,
                "scope_kind": sk,
                "scope_id": si,
                "nickname": str(payload.get("n") or ("管理员" if role == "admin" else "协作者"))[:24],
                "sid": str(payload.get("sid") or ""),
                "exp": int(payload.get("exp") or 0),
            }
        except Exception:
            return None

    def rotate_code(self, role: str, new_code: str | None = None) -> dict[str, Any]:
        if role not in ("admin", "collab"):
            raise ValueError("仅支持重置 admin 或 collab 口令")
        code_val = str(new_code or "").strip() or generate_human_code(10 if role == "admin" else 6)
        if len(code_val) < 4:
            raise ValueError("口令长度至少 4 位")
        with self._lock:
            cfg = self._load_cfg()
            if self._code_collides_locked(cfg, code_val, ignore_key=f"role:{role}"):
                raise ValueError("新口令与现有其他口令冲突，请换一个")
            salt = secrets.token_hex(16)
            cfg[f"{role}_salt"] = salt
            cfg[f"{role}_hash"] = _hash_code(code_val, salt)
            cfg[f"{role}_epoch"] = int(cfg.get(f"{role}_epoch") or 1) + 1
            if role == "collab":
                cfg["collab_hint"] = f"{code_val[:2]}****"
            cfg["updated_at"] = datetime.now().isoformat(timespec="seconds")
            _atomic_write_json(self.config_path, cfg, private=True)
            return {
                "ok": True,
                "role": role,
                "new_code": code_val,
                "epoch": cfg[f"{role}_epoch"],
            }

    def rotate_code_zk(
        self,
        role: str,
        *,
        new_login_token: str,
        new_envelope: str,
        collab_hint: str = "",
    ) -> dict[str, Any]:
        """零知识模式口令轮换：由管理员浏览器在本地重封 data_key 信封，服务端永不接触新明文口令与 data_key。"""
        if role not in ("admin", "collab"):
            raise ValueError("仅支持重置 admin 或 collab 口令")
        tok = str(new_login_token or "").strip()
        env = str(new_envelope or "").strip()
        if len(tok) < 32 or len(env) < 40:
            raise ValueError("零知识轮换载荷不完整")
        with self._lock:
            cfg = self._load_cfg()
            if not cfg.get("crypto_enabled"):
                raise ValueError("当前未启用零知识加密模式")
            if self._token_collides_locked(cfg, tok, ignore_key=f"role:{role}"):
                raise ValueError("新口令与现有其他口令冲突，请换一个")
            salt = secrets.token_hex(16)
            cfg[f"{role}_token_salt"] = salt
            cfg[f"{role}_token_hash"] = _hash_code(tok, salt)
            cfg[f"{role}_envelope"] = env
            cfg[f"{role}_hash"] = ""
            cfg[f"{role}_epoch"] = int(cfg.get(f"{role}_epoch") or 1) + 1
            if role == "collab" and collab_hint:
                cfg["collab_hint"] = str(collab_hint)[:16]
            cfg["updated_at"] = datetime.now().isoformat(timespec="seconds")
            _atomic_write_json(self.config_path, cfg, private=True)
            return {
                "ok": True,
                "role": role,
                "epoch": cfg[f"{role}_epoch"],
                "crypto_enabled": True,
            }

    def public_auth_meta(self) -> dict[str, Any]:
        cfg = self._load_cfg()
        return {
            "admin_epoch": int(cfg.get("admin_epoch") or 1),
            "collab_epoch": int(cfg.get("collab_epoch") or 1),
            "collab_hint": str(cfg.get("collab_hint") or ""),
            "updated_at": str(cfg.get("updated_at") or ""),
            "crypto_enabled": bool(cfg.get("crypto_enabled") and cfg.get("admin_envelope")),
            "kdf_salt": str(cfg.get("kdf_salt") or "") if cfg.get("crypto_enabled") else "",
            "kdf_iters": int(cfg.get("kdf_iters") or DEFAULT_KDF_ITERS) if cfg.get("crypto_enabled") else 0,
            "task_codes": self.list_task_codes_meta(),
            "assignments": self.list_assignments_meta(),
        }

    # -------- 开放范围管理 --------
    def is_batch_allowed(self, role_or_sess: str | dict[str, Any], batch_id: str) -> bool:
        if isinstance(role_or_sess, dict):
            role = str(role_or_sess.get("role") or "")
            sk = str(role_or_sess.get("scope_kind") or "")
            si = str(role_or_sess.get("scope_id") or "")
            if role == "admin":
                return True
            if role != "collab":
                return False
            if sk == "assign":
                asg = self.get_assignment(si)
                return bool(asg and asg.get("enabled") and asg.get("kind") == "batch" and asg.get("target_id") == batch_id)
            if sk:
                return sk == "batch" and si == batch_id
        else:
            role = str(role_or_sess or "")
            if role == "admin":
                return True
            if role != "collab":
                return False
        st = self.load_state()
        return batch_id in set(st.get("published_batches") or [])

    def is_task_allowed(self, role_or_sess: str | dict[str, Any], task: str) -> bool:
        aid = parse_assignment_target(task)
        if aid:
            asg = self.get_assignment(aid)
            if not asg or asg.get("kind") != "task":
                return False
            if isinstance(role_or_sess, dict):
                role = str(role_or_sess.get("role") or "")
                sk = str(role_or_sess.get("scope_kind") or "")
                si = str(role_or_sess.get("scope_id") or "")
                if role == "admin":
                    return True
                return role == "collab" and sk == "assign" and si == aid and bool(asg.get("enabled"))
            return str(role_or_sess or "") == "admin"

        req_stage, req_batch, req_sub = parse_task_target_full(task)
        if not req_stage:
            return False
        norm_batch = f"{req_stage}@{req_batch}" if req_batch else req_stage
        norm_target = f"{req_stage}@{req_batch}:{req_sub}" if (req_batch and req_sub) else norm_batch
        if isinstance(role_or_sess, dict):
            role = str(role_or_sess.get("role") or "")
            sk = str(role_or_sess.get("scope_kind") or "")
            si = str(role_or_sess.get("scope_id") or "")
            if role == "admin":
                return True
            if role != "collab":
                return False
            if sk == "assign":
                return False
            if sk:
                if sk != "task":
                    return False
                sc_stage, sc_batch, sc_sub = parse_task_target_full(si)
                if not sc_stage or sc_stage != req_stage:
                    return False
                if sc_batch:
                    if req_batch != sc_batch:
                        return False
                    if sc_sub:
                        return req_sub == sc_sub
                    return True
                return True
        else:
            role = str(role_or_sess or "")
            if role == "admin":
                return True
            if role != "collab":
                return False
        st = self.load_state()
        pub = set(st.get("published_tasks") or [])
        if norm_target in pub:
            return True
        if req_batch and req_sub and norm_batch in pub:
            return True
        if req_batch and req_stage in pub:
            return True
        return False

    def set_publish(self, *, kind: str, target_id: str, published: bool) -> dict[str, Any]:
        if kind == "task" and not is_valid_task_target(target_id):
            raise ValueError("仅支持 M1~M4 训练集任务或其试卷批次切片")
        with self._lock:
            st = self.load_state()
            key = "published_batches" if kind == "batch" else "published_tasks"
            cur = [str(x) for x in (st.get(key) or []) if str(x) != target_id]
            if published:
                cur.append(target_id)
            st[key] = sorted(set(cur))
            self.save_state(st)
            return {"ok": True, key: st[key]}

    # -------- VLM 配置（仅服务端私密存储）与每日预算熔断 --------
    def load_vlm_secret_config(self) -> dict[str, Any]:
        with self._lock:
            return _read_json(self.vlm_path)

    def save_vlm_secret_config(self, cfg: dict[str, Any]) -> None:
        clean = {
            "provider": str(cfg.get("provider") or "aliyun"),
            "base_url": str(cfg.get("base_url") or "").strip(),
            "api_key": str(cfg.get("api_key") or "").strip(),
            "model": str(cfg.get("model") or "").strip(),
            "input_price_per_m": float(cfg.get("input_price_per_m") or 0.0),
            "output_price_per_m": float(cfg.get("output_price_per_m") or 0.0),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        with self._lock:
            _atomic_write_json(self.vlm_path, clean, private=True)

    def get_vlm_summary(self) -> dict[str, Any]:
        """返回给管理员界面的脱敏 VLM 状态（绝不返回完整明文 API Key）。"""
        st = self.load_state()
        vlm = self.load_vlm_secret_config()
        today = datetime.now().strftime("%Y-%m-%d")
        usage = (st.get("vlm_usage") or {}).get(today) or {
            "calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "estimated_cny": 0.0,
            "by_user": {},
        }
        pol = st.get("vlm_policy") or {}
        configured = bool(vlm.get("base_url") and vlm.get("api_key") and vlm.get("model"))
        return {
            "configured": configured,
            "provider": str(vlm.get("provider") or ""),
            "model": str(vlm.get("model") or ""),
            "base_url": str(vlm.get("base_url") or ""),
            "api_key_masked": mask_api_key(str(vlm.get("api_key") or "")),
            "policy": {
                "enabled": bool(pol.get("enabled", True)),
                "allow_collab": bool(pol.get("allow_collab", True)),
                "daily_budget_cny": float(pol.get("daily_budget_cny", 15.0)),
                "daily_max_calls": int(pol.get("daily_max_calls", 500)),
            },
            "today": today,
            "usage": usage,
        }

    def update_vlm_policy(
        self,
        *,
        enabled: bool | None = None,
        allow_collab: bool | None = None,
        daily_budget_cny: float | None = None,
        daily_max_calls: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            st = self.load_state()
            pol = st.setdefault("vlm_policy", {})
            if enabled is not None:
                pol["enabled"] = bool(enabled)
            if allow_collab is not None:
                pol["allow_collab"] = bool(allow_collab)
            if daily_budget_cny is not None:
                pol["daily_budget_cny"] = max(0.0, round(float(daily_budget_cny), 2))
            if daily_max_calls is not None:
                pol["daily_max_calls"] = max(0, int(daily_max_calls))
            self.save_state(st)
            return self.get_vlm_summary()

    def check_vlm_allowed(self, role: str) -> tuple[bool, str]:
        summary = self.get_vlm_summary()
        if not summary["configured"]:
            return False, "云端尚未配置 VLM API（请由管理员执行 push-vlm 同步配置）"
        pol = summary["policy"]
        if not pol["enabled"]:
            return False, "管理员已暂停云端 VLM API 调用"
        if role != "admin" and not pol["allow_collab"]:
            return False, "管理员当前未对协作者开放 VLM 在线重识功能"
        usage = summary["usage"]
        max_calls = int(pol["daily_max_calls"])
        max_cny = float(pol["daily_budget_cny"])
        if max_calls > 0 and int(usage.get("calls") or 0) >= max_calls:
            return False, f"今日云端 VLM 调用已达安全次数上限（{max_calls} 次），请联系管理员调整"
        if max_cny > 0 and float(usage.get("estimated_cny") or 0.0) >= max_cny:
            return False, f"今日云端 VLM 预估花费已达预算上限（¥{max_cny:.2f}），请联系管理员调整"
        return True, ""

    def record_vlm_usage(
        self,
        *,
        nickname: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_cny: float | None = None,
    ) -> None:
        today = datetime.now().strftime("%Y-%m-%d")
        vlm = self.load_vlm_secret_config()
        if cost_cny is None:
            in_p = float(vlm.get("input_price_per_m") or 2.0)
            out_p = float(vlm.get("output_price_per_m") or 8.0)
            # 保守估算：即使接口未返 token，每次单框调用按约 ¥0.01 计入以防预算失效
            if prompt_tokens > 0 or completion_tokens > 0:
                cost_cny = (prompt_tokens / 1e6) * in_p + (completion_tokens / 1e6) * out_p
            else:
                cost_cny = 0.01
        with self._lock:
            st = self.load_state()
            all_usage = st.setdefault("vlm_usage", {})
            day = all_usage.setdefault(
                today,
                {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "estimated_cny": 0.0, "by_user": {}},
            )
            day["calls"] = int(day.get("calls") or 0) + 1
            day["prompt_tokens"] = int(day.get("prompt_tokens") or 0) + max(0, int(prompt_tokens))
            day["completion_tokens"] = int(day.get("completion_tokens") or 0) + max(0, int(completion_tokens))
            day["estimated_cny"] = round(float(day.get("estimated_cny") or 0.0) + max(0.0, float(cost_cny)), 4)
            by_user = day.setdefault("by_user", {})
            who = str(nickname or "成员")[:24]
            by_user[who] = int(by_user.get(who) or 0) + 1
            # 仅保留最近 30 天记录
            if len(all_usage) > 30:
                for old_k in sorted(all_usage.keys())[:-30]:
                    all_usage.pop(old_k, None)
            self.save_state(st)


class BudgetedVlmClientProxy:
    """包装原生 engine.vlm_client.VlmClient，强制执行云端角色授权与每日预算熔断。"""

    def __init__(self, inner_client: Any, auth_store: CloudAuthStore, role: str, nickname: str):
        self._inner = inner_client
        self._auth = auth_store
        self._role = role
        self._nickname = nickname

    def _guard(self) -> None:
        ok, msg = self._auth.check_vlm_allowed(self._role)
        if not ok:
            raise RuntimeError(msg)

    def _record_from_result(self, res: Any) -> None:
        usage = res.get("usage") if isinstance(res, dict) else None
        pt = int((usage or {}).get("prompt_tokens") or 0)
        ct = int((usage or {}).get("completion_tokens") or 0)
        self._auth.record_vlm_usage(nickname=self._nickname, prompt_tokens=pt, completion_tokens=ct)

    def transcribe_subbox(self, *args, **kwargs):
        self._guard()
        res = self._inner.transcribe_subbox(*args, **kwargs)
        self._record_from_result(res)
        return res

    def call(self, *args, **kwargs):
        self._guard()
        res = self._inner.call(*args, **kwargs)
        self._record_from_result(res)
        return res

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


def build_cloud_vlm_client_factory(auth_store: CloudAuthStore, role: str, nickname: str):
    """生成注入给 ReviewStore.re_ocr_subbox / recognize_boxes 的 client_factory。"""

    def _factory(folder: Path):
        ok, msg = auth_store.check_vlm_allowed(role)
        if not ok:
            raise RuntimeError(msg)
        vlm = auth_store.load_vlm_secret_config()
        from engine.vlm_client import VlmClient, normalize_chat_endpoint

        vlm_cfg = {
            "provider": str(vlm.get("provider") or "aliyun"),
            "base_url": str(vlm.get("base_url") or "").strip(),
            "endpoint": normalize_chat_endpoint(str(vlm.get("base_url") or "").strip()),
            "api_key": str(vlm.get("api_key") or "").strip(),
            "model": str(vlm.get("model") or "").strip(),
        }
        inner = VlmClient(
            folder,
            key=vlm_cfg["api_key"],
            provider=vlm_cfg["provider"],
            base_url=vlm_cfg["base_url"],
            model=vlm_cfg["model"],
            vlm_cfg=vlm_cfg,
        )
        return BudgetedVlmClientProxy(inner, auth_store, role, nickname)

    return _factory
