# -*- coding: utf-8 -*-
"""微信 4.x DB 密钥链（wcdb 源专用）。

还原自 AstrWeChat 1.5.1：config-Ct-zoMT8.js 的 safeEncrypt/safeDecrypt +
Chromium os_crypt v10 约定。
  1) %APPDATA%/weflow/Local State 的 os_crypt.encrypted_key
     = base64("DPAPI" + CryptProtectData(aes_key))  →  DPAPI 解出 32B AES key
  2) WeFlow-config.json 的 decryptKey = "safe:" + base64("v10" + nonce12 + AESGCM)
     →  AESGCM 解出明文 DB key（64 字符 hex）
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path

_WF_DIR = Path(os.environ.get("APPDATA", "")) / "weflow"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def dpapi_unprotect(data: bytes) -> bytes:
    buf = ctypes.create_string_buffer(bytes(data), len(data))
    bin_ = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    out = _DATA_BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(bin_), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError(f"CryptUnprotectData failed err={ctypes.GetLastError()}")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def _aes_key_from_local_state(wf_dir: Path) -> bytes:
    ls = json.loads((wf_dir / "Local State").read_text(encoding="utf-8-sig"))
    enc = base64.b64decode((ls.get("os_crypt") or {}).get("encrypted_key") or "")
    if not enc.startswith(b"DPAPI"):
        raise ValueError("Local State 的 encrypted_key 前缀不是 DPAPI")
    return dpapi_unprotect(enc[5:])


def _aesgcm_decrypt(key: bytes, blob: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if blob[:3] != b"v10":
        raise ValueError("safe: 信封前缀不是 v10")
    return AESGCM(key).decrypt(blob[3:15], blob[15:], None)


def decrypt_safe_value(value: str, aes_key: bytes | None = None) -> str:
    """safe: 信封 → 明文；未加密原样返回。"""
    if not value or not value.startswith("safe:"):
        return value
    aes_key = aes_key or _aes_key_from_local_state(_WF_DIR)
    return _aesgcm_decrypt(aes_key, base64.b64decode(value[5:])).decode("utf-8")


def load_weflow_config(wf_dir: Path | None = None) -> dict:
    wf_dir = wf_dir or _WF_DIR
    return json.loads((wf_dir / "WeFlow-config.json").read_text(encoding="utf-8-sig"))


def get_db_key(cfg: dict | None = None, wf_dir: Path | None = None) -> str:
    cfg = cfg or load_weflow_config(wf_dir)
    return decrypt_safe_value(str(cfg.get("decryptKey") or ""), None)
