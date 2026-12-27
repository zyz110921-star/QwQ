"""Encrypted, per-user API credentials.

Storage envelope
----------------
* Master key (KEK): ``APP_MASTER_KEY`` (32 bytes, base64 or hex) takes
  precedence.  When the env var is unset or empty, the key is read from
  ``<QWQ_DATA_DIR>/app_master_key`` (mode 0600); on first run a new random key
  is generated and persisted there atomically.  It is never stored in the
  database or in the repository.
* Every credential has its own random 256-bit data key (DEK) and is encrypted
  with AES-256-GCM.  The DEK is itself wrapped with the KEK using AES-256-GCM.
* Only ciphertext / nonce / auth tag / wrapped DEK / key_hint are persisted.
  The plaintext key is returned only by :func:`get_credential_secret` at the
  moment it is needed for an outbound model request.

All user-facing reads are scoped by ``user_id``.  A user can never read or
delete another user's credential by guessing its id.
"""

from __future__ import annotations

import base64
import os
import re
import secrets
import sqlite3
from datetime import datetime, timezone
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src.core.storage import (
    load_saved_settings,
    load_user_settings,
    root_data_dir,
    save_saved_settings,
    save_user_settings,
)
from src.core.usage import provider_for_base_url

DB_FILENAME = "qwq.db"
AES_KEY_BYTES = 32
IV_BYTES = 12
TAG_BYTES = 16

_SCHEMA = """
CREATE TABLE IF NOT EXISTS credentials (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL,
  name TEXT NOT NULL,
  provider TEXT NOT NULL DEFAULT '',
  key_hint TEXT NOT NULL,
  ciphertext TEXT NOT NULL,
  iv TEXT NOT NULL,
  auth_tag TEXT NOT NULL,
  wrapped_dek TEXT NOT NULL,
  wrapped_dek_iv TEXT NOT NULL,
  wrapped_dek_tag TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_credentials_user_id ON credentials(user_id);
"""


class CredentialError(RuntimeError):
    """Credential storage/encryption error without exposing secret material."""


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _connection() -> sqlite3.Connection:
    path = root_data_dir() / DB_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(_SCHEMA)
    return conn


def init_db() -> None:
    _connection().close()


def _b64e(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _b64d(value: str) -> bytes:
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except Exception as exc:
        raise CredentialError("credential encryption data is corrupted") from exc


def _split_aead(blob: bytes) -> tuple[str, str]:
    if len(blob) < TAG_BYTES:
        raise CredentialError("credential encryption data is corrupted")
    ciphertext = blob[:-TAG_BYTES]
    tag = blob[-TAG_BYTES:]
    return _b64e(ciphertext), _b64e(tag)


def _join_aead(ciphertext_b64: str, tag_b64: str) -> bytes:
    ciphertext = _b64d(ciphertext_b64)
    tag = _b64d(tag_b64)
    if len(tag) != TAG_BYTES:
        raise CredentialError("credential encryption tag is invalid")
    return ciphertext + tag


def _decode_master_key(raw: str) -> bytes:
    value = str(raw or "").strip()
    if not value:
        raise CredentialError(
            "服务器未配置 APP_MASTER_KEY，无法保存或读取加密后的 API Key"
        )
    if re.fullmatch(r"[0-9a-fA-F]{64}", value):
        decoded = bytes.fromhex(value)
    else:
        padded = value + "=" * (-len(value) % 4)
        try:
            if "-" in value or "_" in value:
                decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
            else:
                try:
                    decoded = base64.b64decode(padded.encode("ascii"), validate=True)
                except Exception:
                    decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        except Exception as exc:
            raise CredentialError(
                "APP_MASTER_KEY 必须是 32 字节密钥的 base64 或 64 位 hex 字符串"
            ) from exc
    if len(decoded) != AES_KEY_BYTES:
        raise CredentialError("APP_MASTER_KEY 解码后必须是 32 字节（256 位）")
    return decoded


MASTER_KEY_FILENAME = "app_master_key"


def load_master_key() -> bytes:
    raw_env = str(os.environ.get("APP_MASTER_KEY", "") or "").strip()
    if raw_env:
        return _decode_master_key(raw_env)

    key_path = root_data_dir() / MASTER_KEY_FILENAME
    if key_path.is_file():
        return _decode_master_key(key_path.read_text(encoding="utf-8"))

    key_path.parent.mkdir(parents=True, exist_ok=True)
    encoded = base64.b64encode(secrets.token_bytes(AES_KEY_BYTES)).decode("ascii")
    try:
        fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _decode_master_key(key_path.read_text(encoding="utf-8"))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(encoded + "\n")
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    return _decode_master_key(encoded)


def _aad(user_id: int, credential_id: str, purpose: str) -> bytes:
    return f"qwq-credential:{purpose}:{int(user_id)}:{credential_id}".encode("utf-8")


def _encrypt_with_key(
    key: bytes, plaintext: bytes, user_id: int, credential_id: str, purpose: str
) -> tuple[str, str, str]:
    iv = os.urandom(IV_BYTES)
    blob = AESGCM(key).encrypt(iv, plaintext, _aad(user_id, credential_id, purpose))
    ciphertext, auth_tag = _split_aead(blob)
    return ciphertext, _b64e(iv), auth_tag


def _decrypt_with_key(
    key: bytes,
    ciphertext_b64: str,
    iv_b64: str,
    tag_b64: str,
    user_id: int,
    credential_id: str,
    purpose: str,
) -> bytes:
    nonce = _b64d(iv_b64)
    if len(nonce) != IV_BYTES:
        raise CredentialError("credential encryption nonce is invalid")
    combined = _join_aead(ciphertext_b64, tag_b64)
    try:
        return AESGCM(key).decrypt(nonce, combined, _aad(user_id, credential_id, purpose))
    except Exception as exc:
        raise CredentialError(
            "无法解密 API Key：APP_MASTER_KEY 可能已更换，或凭据数据已损坏"
        ) from exc


def _key_hint(api_key: str) -> str:
    value = str(api_key or "").strip()
    if len(value) <= 10:
        return "已配置"
    return value[:3] + "…" + value[-4:]


def _metadata(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "provider": row["provider"],
        "key_hint": row["key_hint"],
        "created_at": row["created_at"],
    }


def _encrypt_secret(
    *, user_id: int, credential_id: str, api_key: str
) -> dict[str, str]:
    kek = load_master_key()
    dek = os.urandom(AES_KEY_BYTES)
    wrapped = AESGCM(kek).encrypt(
        iv := os.urandom(IV_BYTES),
        dek,
        _aad(user_id, credential_id, "dek"),
    )
    wrapped_ciphertext, wrapped_tag = _split_aead(wrapped)
    ciphertext, iv_b64, auth_tag = _encrypt_with_key(
        dek,
        str(api_key).encode("utf-8"),
        user_id,
        credential_id,
        "secret",
    )
    return {
        "ciphertext": ciphertext,
        "iv": iv_b64,
        "auth_tag": auth_tag,
        "wrapped_dek": wrapped_ciphertext,
        "wrapped_dek_iv": _b64e(iv),
        "wrapped_dek_tag": wrapped_tag,
    }


def _decrypt_secret(row: sqlite3.Row) -> str:
    kek = load_master_key()
    wrapped = _join_aead(row["wrapped_dek"], row["wrapped_dek_tag"])
    wrapped_iv = _b64d(row["wrapped_dek_iv"])
    if len(wrapped_iv) != IV_BYTES:
        raise CredentialError("credential wrapping nonce is invalid")
    try:
        dek = AESGCM(kek).decrypt(
            wrapped_iv,
            wrapped,
            _aad(int(row["user_id"]), row["id"], "dek"),
        )
    except Exception as exc:
        raise CredentialError(
            "无法解密 API Key：APP_MASTER_KEY 可能已更换，或凭据数据已损坏"
        ) from exc
    plaintext = _decrypt_with_key(
        dek,
        row["ciphertext"],
        row["iv"],
        row["auth_tag"],
        int(row["user_id"]),
        row["id"],
        "secret",
    )
    return plaintext.decode("utf-8")


def create_credential(
    user_id: int,
    api_key: str,
    *,
    name: str = "默认 API Key",
    provider: str = "",
) -> dict[str, Any]:
    secret = str(api_key or "").strip()
    if not secret:
        raise CredentialError("API Key 不能为空")
    credential_id = "cred_" + secrets.token_urlsafe(15)
    encrypted = _encrypt_secret(
        user_id=user_id, credential_id=credential_id, api_key=secret
    )
    now = _now_iso()
    conn = _connection()
    try:
        conn.execute(
            """
            INSERT INTO credentials
              (id, user_id, name, provider, key_hint, ciphertext, iv, auth_tag,
               wrapped_dek, wrapped_dek_iv, wrapped_dek_tag, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                credential_id,
                int(user_id),
                str(name or "默认 API Key").strip()[:120] or "默认 API Key",
                str(provider or "").strip()[:60],
                _key_hint(secret),
                encrypted["ciphertext"],
                encrypted["iv"],
                encrypted["auth_tag"],
                encrypted["wrapped_dek"],
                encrypted["wrapped_dek_iv"],
                encrypted["wrapped_dek_tag"],
                now,
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "id": credential_id,
        "name": str(name or "默认 API Key").strip()[:120] or "默认 API Key",
        "provider": str(provider or "").strip()[:60],
        "key_hint": _key_hint(secret),
        "created_at": now,
    }


def get_credential_metadata(user_id: int, credential_id: str) -> dict[str, Any] | None:
    conn = _connection()
    try:
        row = conn.execute(
            "SELECT * FROM credentials WHERE id = ? AND user_id = ?",
            (str(credential_id), int(user_id)),
        ).fetchone()
    finally:
        conn.close()
    return _metadata(row) if row else None


def list_credentials(user_id: int) -> list[dict[str, Any]]:
    conn = _connection()
    try:
        rows = conn.execute(
            "SELECT * FROM credentials WHERE user_id = ? ORDER BY created_at DESC, id DESC",
            (int(user_id),),
        ).fetchall()
    finally:
        conn.close()
    return [_metadata(row) for row in rows]


def count_credentials(user_id: int) -> int:
    conn = _connection()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM credentials WHERE user_id = ?",
            (int(user_id),),
        ).fetchone()
    finally:
        conn.close()
    return int(row["n"]) if row else 0


def get_credential_secret(user_id: int, credential_id: str) -> str | None:
    conn = _connection()
    try:
        row = conn.execute(
            "SELECT * FROM credentials WHERE id = ? AND user_id = ?",
            (str(credential_id), int(user_id)),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return _decrypt_secret(row)


def update_credential(
    user_id: int,
    credential_id: str,
    *,
    api_key: str | None = None,
    provider: str | None = None,
    name: str | None = None,
) -> dict[str, Any] | None:
    """Update metadata and optionally re-encrypt the secret.

    An empty/omitted ``api_key`` keeps the existing ciphertext, iv and tag
    untouched, which is what the settings form sends when the user did not
    edit the key.
    """
    conn = _connection()
    try:
        row = conn.execute(
            "SELECT * FROM credentials WHERE id = ? AND user_id = ?",
            (str(credential_id), int(user_id)),
        ).fetchone()
        if row is None:
            return None
        updates: dict[str, Any] = {}
        if name is not None:
            updates["name"] = str(name).strip()[:120] or "默认 API Key"
        if provider is not None:
            updates["provider"] = str(provider).strip()[:60]
        secret = str(api_key or "").strip()
        if secret:
            encrypted = _encrypt_secret(
                user_id=int(user_id), credential_id=str(credential_id), api_key=secret
            )
            updates.update(
                {
                    "ciphertext": encrypted["ciphertext"],
                    "iv": encrypted["iv"],
                    "auth_tag": encrypted["auth_tag"],
                    "wrapped_dek": encrypted["wrapped_dek"],
                    "wrapped_dek_iv": encrypted["wrapped_dek_iv"],
                    "wrapped_dek_tag": encrypted["wrapped_dek_tag"],
                    "key_hint": _key_hint(secret),
                }
            )
        if updates:
            updates["updated_at"] = _now_iso()
            assignments = ", ".join(f"{key} = ?" for key in updates)
            conn.execute(
                f"UPDATE credentials SET {assignments} WHERE id = ? AND user_id = ?",
                (*updates.values(), str(credential_id), int(user_id)),
            )
            conn.commit()
        updated = conn.execute(
            "SELECT * FROM credentials WHERE id = ? AND user_id = ?",
            (str(credential_id), int(user_id)),
        ).fetchone()
    finally:
        conn.close()
    return _metadata(updated) if updated else None


def delete_credential(user_id: int, credential_id: str) -> bool:
    conn = _connection()
    try:
        cursor = conn.execute(
            "DELETE FROM credentials WHERE id = ? AND user_id = ?",
            (str(credential_id), int(user_id)),
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def delete_all_credentials(user_id: int) -> int:
    conn = _connection()
    try:
        cursor = conn.execute(
            "DELETE FROM credentials WHERE user_id = ?", (int(user_id),)
        )
        conn.commit()
        return cursor.rowcount
    finally:
        conn.close()


def _default_credential_name(provider: str) -> str:
    return (provider + " API Key").strip() if provider else "默认 API Key"


def migrate_user_plaintext_settings(user_id: int) -> bool:
    """Encrypt a legacy ``settings.json.api_key`` and replace it with an id.

    This is intentionally idempotent.  If encryption fails (for example the
    server is missing APP_MASTER_KEY), the plaintext file is left untouched so
    the operator can fix the key configuration and retry.
    """
    settings = load_user_settings(user_id)
    api_key = str(settings.get("api_key") or "").strip()
    if not api_key:
        return False
    credential_id = str(settings.get("credential_id") or "").strip()
    if credential_id and get_credential_metadata(user_id, credential_id) is not None:
        pass
    else:
        provider = provider_for_base_url(str(settings.get("base_url") or ""))
        meta = create_credential(
            user_id,
            api_key,
            name=_default_credential_name(provider),
            provider=provider,
        )
        settings["credential_id"] = meta["id"]
    settings.pop("api_key", None)
    save_user_settings(user_id, settings)
    return True


def migrate_root_plaintext_settings(owner_id: int) -> bool:
    """Move a legacy root settings api_key into the owner and scrub the root.

    The root ``settings.json`` predates multi-user mode.  In multi-user mode it
    is not used for requests, but it must not keep a plaintext key on disk.
    """
    root = load_saved_settings()
    root_key = str(root.get("api_key") or "").strip()
    if not root_key:
        return False
    migrate_user_plaintext_settings(owner_id)
    owner_settings = load_user_settings(owner_id)
    active_id = str(owner_settings.get("credential_id") or "").strip()
    if not active_id or get_credential_metadata(owner_id, active_id) is None:
        provider = provider_for_base_url(
            str(owner_settings.get("base_url") or root.get("base_url") or "")
        )
        meta = create_credential(
            owner_id,
            root_key,
            name=_default_credential_name(provider),
            provider=provider,
        )
        owner_settings["credential_id"] = meta["id"]
        for key in ("base_url", "model", "timeout", "read_timeout", "max_tokens", "temperature"):
            if key in root and key not in owner_settings:
                owner_settings[key] = root[key]
        save_user_settings(owner_id, owner_settings)
    root.pop("api_key", None)
    save_saved_settings(root)
    return True
