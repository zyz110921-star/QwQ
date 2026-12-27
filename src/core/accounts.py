"""SQLite-backed accounts, sessions, invite links and per-user quotas.

This module is the control plane for multi-user QwQ. Per-user workflow and
API-setting files remain in per-user directories managed by ``storage``.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

from src.core.storage import root_data_dir

DB_FILENAME = "qwq.db"
SESSION_TTL_DAYS = 14
# Sessions are slid forward once less than this much of their TTL remains.
SESSION_RENEW_THRESHOLD_DAYS = SESSION_TTL_DAYS / 2

DEFAULT_QUOTAS = {
    "owner": {"daily_generations": 200, "daily_runs": 500, "max_workflows": 200},
    "member": {"daily_generations": 50, "daily_runs": 200, "max_workflows": 50},
}

_USERNAME_RE = re.compile(r"^[^\s/\\\x00-\x1f\x7f]{2,32}$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'member' CHECK(role IN ('owner', 'member')),
  is_active INTEGER NOT NULL DEFAULT 1,
  daily_generations INTEGER NOT NULL DEFAULT 50,
  daily_runs INTEGER NOT NULL DEFAULT 200,
  max_workflows INTEGER NOT NULL DEFAULT 50,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invites (
  code TEXT PRIMARY KEY,
  created_by INTEGER NOT NULL REFERENCES users(id),
  role TEXT NOT NULL DEFAULT 'member',
  max_uses INTEGER NOT NULL DEFAULT 1,
  uses INTEGER NOT NULL DEFAULT 0,
  default_daily_generations INTEGER NOT NULL DEFAULT 50,
  default_daily_runs INTEGER NOT NULL DEFAULT 200,
  default_max_workflows INTEGER NOT NULL DEFAULT 50,
  expires_at TEXT,
  revoked INTEGER NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_daily (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  day TEXT NOT NULL,
  generations INTEGER NOT NULL DEFAULT 0,
  runs INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (user_id, day)
);
"""

_init_lock = threading.Lock()
_initialized_paths: set[str] = set()


class AccountError(ValueError):
    """User-facing account / invite / quota error."""


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _future_iso(days: int) -> str:
    return (
        (datetime.now(timezone.utc) + timedelta(days=days))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _today() -> str:
    return datetime.now().astimezone().date().isoformat()


def db_path():
    return root_data_dir() / DB_FILENAME


def _ensure_root() -> None:
    root = root_data_dir()
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass


def _connect() -> sqlite3.Connection:
    _ensure_root()
    path = db_path()
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL lets concurrent readers proceed while a writer holds the DB, and
    # busy_timeout makes short write contention wait instead of failing.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 10000")
    key = str(path.resolve())
    with _init_lock:
        if key not in _initialized_paths:
            conn.executescript(_SCHEMA)
            conn.commit()
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            _initialized_paths.add(key)
    return conn


def init_db() -> None:
    _connect().close()


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    iterations = 200_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations, salt_hex, digest_hex = stored.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iterations),
        )
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def _validate_username(username: Any) -> str:
    if not isinstance(username, str):
        raise AccountError("用户名必须是字符串")
    name = username.strip()
    if not _USERNAME_RE.match(name):
        raise AccountError("用户名需为 2-32 个字符，不能包含空格、斜杠或控制字符")
    return name


def _validate_password(password: Any) -> str:
    if not isinstance(password, str) or len(password) < 8:
        raise AccountError("密码至少需要 8 个字符")
    if len(password) > 200:
        raise AccountError("密码过长")
    return password


def _public_user(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "username": row["username"],
        "role": row["role"],
        "is_active": bool(row["is_active"]),
        "created_at": row["created_at"],
        "quota": {
            "daily_generations": row["daily_generations"],
            "daily_runs": row["daily_runs"],
            "max_workflows": row["max_workflows"],
        },
    }


def count_users() -> int:
    conn = _connect()
    try:
        return int(conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"])
    finally:
        conn.close()


def get_user_by_id(user_id: int) -> dict[str, Any] | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
    finally:
        conn.close()
    return _public_user(row) if row else None


def get_user_by_username(username: str) -> dict[str, Any] | None:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ?", (str(username).strip(),)
        ).fetchone()
    finally:
        conn.close()
    return _public_user(row) if row else None


def setup_owner(username: str, password: str) -> dict[str, Any]:
    name = _validate_username(username)
    password = _validate_password(password)
    quotas = DEFAULT_QUOTAS["owner"]
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        exists = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        if exists:
            conn.rollback()
            raise AccountError("系统已经初始化，请直接登录")
        try:
            cursor = conn.execute(
                """
                INSERT INTO users
                  (username, password_hash, role, daily_generations, daily_runs, max_workflows, created_at)
                VALUES (?, ?, 'owner', ?, ?, ?, ?)
                """,
                (
                    name,
                    _hash_password(password),
                    quotas["daily_generations"],
                    quotas["daily_runs"],
                    quotas["max_workflows"],
                    _now_iso(),
                ),
            )
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise AccountError("用户名已存在") from exc
        user_id = cursor.lastrowid
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()
    return get_user_by_id(user_id)  # type: ignore[return-value]


def authenticate(username: str, password: str) -> dict[str, Any] | None:
    if not isinstance(username, str) or not isinstance(password, str):
        return None
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ?", (username.strip(),)
        ).fetchone()
    finally:
        conn.close()
    if row is None or not row["is_active"]:
        return None
    if not _verify_password(password, row["password_hash"]):
        return None
    return _public_user(row)


def _new_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO sessions (token_hash, user_id, created_at, expires_at)
            VALUES (?, ?, ?, ?)
            """,
            (token_hash, int(user_id), _now_iso(), _future_iso(SESSION_TTL_DAYS)),
        )
        # Opportunistically prune expired sessions.
        conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (_now_iso(),))
        conn.commit()
    finally:
        conn.close()
    return token


def create_session(user_id: int) -> str:
    return _new_session(user_id)


def get_session_user(token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    conn = _connect()
    try:
        row = conn.execute(
            """
            SELECT u.*, s.expires_at AS session_expires_at
            FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ?
            """,
            (token_hash,),
        ).fetchone()
        if row is None:
            return None
        if row["session_expires_at"] <= _now_iso():
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            conn.commit()
            return None
        if not row["is_active"]:
            return None
        return _public_user(row)
    finally:
        conn.close()


def renew_session(token: str | None) -> str | None:
    """Slide a session's expiry forward once it is past half its TTL.

    Returns the new ``expires_at`` when the session was renewed, else None.
    """
    if not token:
        return None
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT expires_at FROM sessions WHERE token_hash = ?", (token_hash,)
        ).fetchone()
        if row is None:
            return None
        expires_at = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
        remaining = expires_at - datetime.now(timezone.utc)
        if remaining > timedelta(days=SESSION_RENEW_THRESHOLD_DAYS):
            return None
        new_expiry = _future_iso(SESSION_TTL_DAYS)
        conn.execute(
            "UPDATE sessions SET expires_at = ? WHERE token_hash = ?",
            (new_expiry, token_hash),
        )
        conn.commit()
        return new_expiry
    finally:
        conn.close()


def delete_session(token: str | None) -> None:
    if not token:
        return
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    conn = _connect()
    try:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        conn.commit()
    finally:
        conn.close()


def delete_user_sessions(user_id: int) -> None:
    conn = _connect()
    try:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (int(user_id),))
        conn.commit()
    finally:
        conn.close()


def _public_invite(row: sqlite3.Row) -> dict[str, Any]:
    now = _now_iso()
    expires_at = row["expires_at"]
    active = (
        not row["revoked"]
        and row["uses"] < row["max_uses"]
        and (expires_at is None or expires_at > now)
    )
    return {
        "code": row["code"],
        "role": row["role"],
        "max_uses": row["max_uses"],
        "uses": row["uses"],
        "expires_at": expires_at,
        "revoked": bool(row["revoked"]),
        "active": active,
        "created_at": row["created_at"],
        "note": row["note"],
        "quota": {
            "daily_generations": row["default_daily_generations"],
            "daily_runs": row["default_daily_runs"],
            "max_workflows": row["default_max_workflows"],
        },
    }


def create_invite(
    created_by: int,
    *,
    max_uses: int = 1,
    expires_days: int = 7,
    daily_generations: int | None = None,
    daily_runs: int | None = None,
    max_workflows: int | None = None,
    note: str = "",
) -> dict[str, Any]:
    try:
        max_uses = int(max_uses)
        expires_days = int(expires_days)
    except (TypeError, ValueError) as exc:
        raise AccountError("邀请参数必须是数字") from exc
    if not 1 <= max_uses <= 1000:
        raise AccountError("邀请使用次数必须在 1-1000 之间")
    if not 0 <= expires_days <= 365:
        raise AccountError("邀请有效天数必须在 0-365 之间")
    defaults = DEFAULT_QUOTAS["member"]
    quota = {
        "daily_generations": defaults["daily_generations"]
        if daily_generations is None
        else int(daily_generations),
        "daily_runs": defaults["daily_runs"] if daily_runs is None else int(daily_runs),
        "max_workflows": defaults["max_workflows"]
        if max_workflows is None
        else int(max_workflows),
    }
    if any(value < 0 or value > 1_000_000 for value in quota.values()):
        raise AccountError("配额必须在 0-1000000 之间")
    code = secrets.token_urlsafe(18)
    expires_at = _future_iso(expires_days) if expires_days > 0 else None
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO invites
              (code, created_by, role, max_uses, uses, default_daily_generations,
               default_daily_runs, default_max_workflows, expires_at, note, created_at)
            VALUES (?, ?, 'member', ?, 0, ?, ?, ?, ?, ?, ?)
            """,
            (
                code,
                int(created_by),
                max_uses,
                quota["daily_generations"],
                quota["daily_runs"],
                quota["max_workflows"],
                expires_at,
                str(note or "").strip()[:200],
                _now_iso(),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "code": code,
        "role": "member",
        "max_uses": max_uses,
        "uses": 0,
        "expires_at": expires_at,
        "revoked": False,
        "active": True,
        "created_at": _now_iso(),
        "note": str(note or "").strip()[:200],
        "quota": quota,
    }


def list_invites() -> list[dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute("SELECT * FROM invites ORDER BY created_at DESC").fetchall()
    finally:
        conn.close()
    return [_public_invite(row) for row in rows]


def revoke_invite(code: str) -> bool:
    conn = _connect()
    try:
        cursor = conn.execute("UPDATE invites SET revoked = 1 WHERE code = ?", (code,))
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def register_with_invite(invite_code: str, username: str, password: str) -> dict[str, Any]:
    code = str(invite_code or "").strip()
    name = _validate_username(username)
    password = _validate_password(password)
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        invite = conn.execute("SELECT * FROM invites WHERE code = ?", (code,)).fetchone()
        if invite is None:
            conn.rollback()
            raise AccountError("邀请码无效")
        if invite["revoked"]:
            conn.rollback()
            raise AccountError("邀请链接已失效")
        if invite["uses"] >= invite["max_uses"]:
            conn.rollback()
            raise AccountError("邀请链接已用完")
        if invite["expires_at"] is not None and invite["expires_at"] <= _now_iso():
            conn.rollback()
            raise AccountError("邀请链接已过期")
        try:
            cursor = conn.execute(
                """
                INSERT INTO users
                  (username, password_hash, role, daily_generations, daily_runs,
                   max_workflows, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    _hash_password(password),
                    invite["role"],
                    invite["default_daily_generations"],
                    invite["default_daily_runs"],
                    invite["default_max_workflows"],
                    _now_iso(),
                ),
            )
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise AccountError("用户名已存在") from exc
        conn.execute(
            "UPDATE invites SET uses = uses + 1 WHERE code = ?", (code,)
        )
        user_id = cursor.lastrowid
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()
    return get_user_by_id(user_id)  # type: ignore[return-value]


def list_users_with_usage() -> list[dict[str, Any]]:
    day = _today()
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT u.*,
                   COALESCE(d.generations, 0) AS used_generations,
                   COALESCE(d.runs, 0) AS used_runs
            FROM users u
            LEFT JOIN usage_daily d ON d.user_id = u.id AND d.day = ?
            ORDER BY u.id
            """,
            (day,),
        ).fetchall()
    finally:
        conn.close()
    result = []
    for row in rows:
        user = _public_user(row)
        user["usage_today"] = {
            "generations": row["used_generations"],
            "runs": row["used_runs"],
        }
        result.append(user)
    return result


def update_user(
    user_id: int,
    *,
    daily_generations: int | None = None,
    daily_runs: int | None = None,
    max_workflows: int | None = None,
    is_active: bool | None = None,
) -> dict[str, Any]:
    updates: dict[str, Any] = {}
    for key, value in (
        ("daily_generations", daily_generations),
        ("daily_runs", daily_runs),
        ("max_workflows", max_workflows),
    ):
        if value is None:
            continue
        try:
            number = int(value)
        except (TypeError, ValueError) as exc:
            raise AccountError(f"{key} 必须是整数") from exc
        if not 0 <= number <= 1_000_000:
            raise AccountError(f"{key} 必须在 0-1000000 之间")
        updates[key] = number
    if is_active is not None:
        updates["is_active"] = 1 if is_active else 0
    if not updates:
        raise AccountError("没有需要更新的字段")
    conn = _connect()
    try:
        target = conn.execute(
            "SELECT * FROM users WHERE id = ?", (int(user_id),)
        ).fetchone()
        if target is None:
            raise AccountError("用户不存在")
        if target["role"] == "owner" and updates.get("is_active") == 0:
            raise AccountError("不能停用管理员账号")
        assignments = ", ".join(f"{key} = ?" for key in updates)
        conn.execute(
            f"UPDATE users SET {assignments} WHERE id = ?",
            (*updates.values(), int(user_id)),
        )
        if updates.get("is_active") == 0:
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (int(user_id),))
        conn.commit()
    finally:
        conn.close()
    user = get_user_by_id(user_id)
    if user is None:
        raise AccountError("用户不存在")
    return user


def consume_usage(user_id: int, kind: str) -> tuple[bool, str]:
    """Increment today's usage counter if the user's quota allows it.

    ``kind`` is ``generations`` or ``runs``. Returns ``(allowed, message)``.
    """
    if kind not in ("generations", "runs"):
        raise ValueError("kind must be generations or runs")
    column = "daily_" + kind
    label = "生成" if kind == "generations" else "运行"
    day = _today()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute(
            "SELECT * FROM users WHERE id = ?", (int(user_id),)
        ).fetchone()
        if user is None or not user["is_active"]:
            conn.rollback()
            return False, "账号不可用"
        limit = int(user[column])
        usage = conn.execute(
            "SELECT generations, runs FROM usage_daily WHERE user_id = ? AND day = ?",
            (int(user_id), day),
        ).fetchone()
        used = int(usage[kind]) if usage else 0
        if used >= limit:
            conn.rollback()
            return False, f"今日{label}配额已用完（{used}/{limit}）"
        if usage:
            conn.execute(
                f"UPDATE usage_daily SET {kind} = {kind} + 1 WHERE user_id = ? AND day = ?",
                (int(user_id), day),
            )
        else:
            values = {"generations": 0, "runs": 0}
            values[kind] = 1
            conn.execute(
                """
                INSERT INTO usage_daily (user_id, day, generations, runs)
                VALUES (?, ?, ?, ?)
                """,
                (int(user_id), day, values["generations"], values["runs"]),
            )
        conn.commit()
        return True, ""
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def usage_today(user_id: int) -> dict[str, int]:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT generations, runs FROM usage_daily WHERE user_id = ? AND day = ?",
            (int(user_id), _today()),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"generations": 0, "runs": 0}
    return {"generations": int(row["generations"]), "runs": int(row["runs"])}
