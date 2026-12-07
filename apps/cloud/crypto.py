# -*- coding: utf-8 -*-
"""云端零知识静态加密原语（Python 端，与前端 cloud_crypto.js 字节级完全互通）。

安全模型：
- 算法：RFC 8439 ChaCha20-Poly1305（认证加密，Python 端走 OpenSSL C 硬件加速，浏览器端纯 JS HTTP/HTTPS 通用）。
- 文件格式：MAGIC(6B: b"AGENC1") + NONCE(12B) + CIPHERTEXT + POLY1305_TAG(16B)，单文件仅增 34 字节。
- 口令分流（零知识登录）：
  - login_token = PBKDF2-HMAC-SHA256(passcode, "ag_auth_v1:" + kdf_salt, kdf_iters).hex()  -> 发给服务端验身份
  - unlock_key  = PBKDF2-HMAC-SHA256(passcode, "ag_unlk_v1:" + kdf_salt, kdf_iters)        -> 永不发给服务端，本地拆信封
- 信封加密：
  - 所有图片使用随机 32 字节 data_key 加密；
  - data_key 分别用 admin / collab 的 unlock_key 加密存为 base64 信封；
  - 更换协作者口令时仅重包 66 字节信封，无需重新加密任何图片。
"""
from __future__ import annotations

import base64
import hashlib
import os
import secrets
from pathlib import Path
from typing import Any

ENC_MAGIC = b"AGENC1"
NONCE_LEN = 12
KEY_LEN = 32
TAG_LEN = 16
DEFAULT_KDF_ITERS = 20_000
ENC_SUFFIX = ".enc"

_AUTH_DOMAIN = "ag_auth_v1:"
_UNLOCK_DOMAIN = "ag_unlk_v1:"


def _get_aead_cls():
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    return ChaCha20Poly1305


def generate_kdf_salt() -> str:
    return secrets.token_hex(16)


def generate_data_key() -> bytes:
    return secrets.token_bytes(KEY_LEN)


def derive_passcode_keys(passcode: str, kdf_salt: str, iters: int = DEFAULT_KDF_ITERS) -> tuple[str, bytes]:
    """由用户口令派生 (login_token_hex, unlock_key_32b)，两条派生链彼此不可逆推导。"""
    raw = str(passcode or "").strip().encode("utf-8")
    n = max(1_000, int(iters or DEFAULT_KDF_ITERS))
    login_tok = hashlib.pbkdf2_hmac("sha256", raw, f"{_AUTH_DOMAIN}{kdf_salt}".encode("utf-8"), n, dklen=32).hex()
    unlock_key = hashlib.pbkdf2_hmac("sha256", raw, f"{_UNLOCK_DOMAIN}{kdf_salt}".encode("utf-8"), n, dklen=KEY_LEN)
    return login_tok, unlock_key


def encrypt_bytes(plaintext: bytes, key: bytes, *, aad: bytes = b"") -> bytes:
    """使用 ChaCha20-Poly1305 加密任意字节串，输出 AGENC1 + nonce(12) + ct + tag(16)。"""
    if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_LEN:
        raise ValueError("密钥长度必须为 32 字节")
    nonce = os.urandom(NONCE_LEN)
    aead = _get_aead_cls()(bytes(key))
    ct = aead.encrypt(nonce, plaintext, aad or None)
    return ENC_MAGIC + nonce + ct


def decrypt_bytes(blob: bytes, key: bytes, *, aad: bytes = b"") -> bytes:
    """解密 AGENC1 格式密文并校验 Poly1305 完整性标签。"""
    if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_LEN:
        raise ValueError("密钥长度必须为 32 字节")
    if len(blob) < len(ENC_MAGIC) + NONCE_LEN + TAG_LEN:
        raise ValueError("密文长度不合法")
    if blob[: len(ENC_MAGIC)] != ENC_MAGIC:
        raise ValueError("密文头标识不匹配")
    nonce = blob[len(ENC_MAGIC) : len(ENC_MAGIC) + NONCE_LEN]
    ct = blob[len(ENC_MAGIC) + NONCE_LEN :]
    aead = _get_aead_cls()(bytes(key))
    return aead.decrypt(nonce, ct, aad or None)


def is_encrypted_blob(blob: bytes) -> bool:
    return isinstance(blob, (bytes, bytearray)) and len(blob) >= len(ENC_MAGIC) + NONCE_LEN + TAG_LEN and blob[: len(ENC_MAGIC)] == ENC_MAGIC


def seal_key_envelope(data_key: bytes, unlock_key: bytes) -> str:
    """将 32 字节 data_key 用 unlock_key 封入 base64 密钥信封。"""
    if len(data_key) != KEY_LEN:
        raise ValueError("data_key 必须为 32 字节")
    return base64.b64encode(encrypt_bytes(data_key, unlock_key)).decode("ascii")


def open_key_envelope(envelope_b64: str, unlock_key: bytes) -> bytes:
    """用 unlock_key 解开 base64 密钥信封，返回 32 字节 data_key。"""
    raw = base64.b64decode(str(envelope_b64 or "").strip().encode("ascii"))
    dk = decrypt_bytes(raw, unlock_key)
    if len(dk) != KEY_LEN:
        raise ValueError("解开的 data_key 长度异常")
    return dk


def encrypt_file(src_path: Path, dst_path: Path, key: bytes) -> int:
    """加密本地文件写入目标路径，返回密文字节数。"""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    enc = encrypt_bytes(Path(src_path).read_bytes(), key)
    tmp = dst_path.with_suffix(dst_path.suffix + ".tmp")
    tmp.write_bytes(enc)
    os.replace(tmp, dst_path)
    return len(enc)


def decrypt_file(src_path: Path, dst_path: Path, key: bytes) -> int:
    """解密本地 .enc 文件还原为原始字节写入目标路径，返回明文字节数。"""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    plain = decrypt_bytes(Path(src_path).read_bytes(), key)
    tmp = dst_path.with_suffix(dst_path.suffix + ".tmp")
    tmp.write_bytes(plain)
    os.replace(tmp, dst_path)
    return len(plain)


def strip_enc_suffix(name: str) -> str:
    s = str(name or "")
    return s[: -len(ENC_SUFFIX)] if s.lower().endswith(ENC_SUFFIX) else s


def logical_image_stem(name: str) -> str:
    """统一提取普通图或 .enc 图的逻辑 stem（例如 foo.jpg.enc -> foo，2026.10.0001.物理.webp.enc -> 2026.10.0001.物理）。"""
    return Path(strip_enc_suffix(name)).stem


def logical_image_ext(name: str) -> str:
    """返回去掉 .enc 后的真实图片后缀（小写，含点号）。"""
    return Path(strip_enc_suffix(name)).suffix.lower()


def build_zero_knowledge_bundle(
    *,
    admin_code: str,
    collab_code: str,
    data_key: bytes | None = None,
    kdf_salt: str | None = None,
    kdf_iters: int = DEFAULT_KDF_ITERS,
) -> dict[str, Any]:
    """在客户端生成完整的零知识配置素材（绝不含明文口令与明文 data_key，可直接安全发给服务端保存）。"""
    dk = data_key if data_key is not None else generate_data_key()
    salt = kdf_salt or generate_kdf_salt()
    iters = max(1_000, int(kdf_iters or DEFAULT_KDF_ITERS))
    admin_tok, admin_unlk = derive_passcode_keys(admin_code, salt, iters)
    collab_tok, collab_unlk = derive_passcode_keys(collab_code, salt, iters)
    return {
        "kdf_salt": salt,
        "kdf_iters": iters,
        "admin_login_token": admin_tok,
        "admin_envelope": seal_key_envelope(dk, admin_unlk),
        "collab_login_token": collab_tok,
        "collab_envelope": seal_key_envelope(dk, collab_unlk),
        "collab_hint": f"{str(collab_code).strip()[:2]}****",
    }
