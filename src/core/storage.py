"""Local persistence for QwQ: user API settings and saved workflows.

All data lives under ``QWQ_DATA_DIR`` (default: ``~/.qwq``):

- ``settings.json`` - the user's LLM API configuration (mode 0600)
- ``workflows/<id>.json`` - saved workflows plus metadata (mode 0600)

In multi-user mode each account gets its own directory under
``users/<user_id>/``.  A context variable selects the current account's
directory for the duration of a request; without a scope the legacy root
directory is used (single-user / CLI / tests).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.validators.workflow_validator import validate_workflow

_SETTINGS_KEYS = (
    # api_key is kept only for local single-user mode (QWQ_AUTH_DISABLED=1).
    # Authenticated multi-user servers store credentials encrypted in SQLite
    # and only reference them here by credential_id.
    "api_key",
    "credential_id",
    "base_url",
    "model",
    "timeout",
    "read_timeout",
    "max_tokens",
    "temperature",
)

_WORKFLOW_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _lock_for_path(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _PATH_LOCKS_GUARD:
        return _PATH_LOCKS.setdefault(key, threading.RLock())


def saved_settings_lock() -> threading.RLock:
    """Process-local lock for an atomic settings read-modify-write cycle."""
    return _lock_for_path(settings_path())


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


_current_user_dir: ContextVar[Path | None] = ContextVar("qwq_user_dir", default=None)
_env_settings_allowed: ContextVar[bool] = ContextVar(
    "qwq_env_settings_allowed", default=True
)
_current_user_id: ContextVar[int | None] = ContextVar("qwq_current_user_id", default=None)


def root_data_dir() -> Path:
    raw = os.environ.get("QWQ_DATA_DIR")
    return Path(raw).expanduser() if raw else Path.home() / ".qwq"


def data_dir() -> Path:
    scoped = _current_user_dir.get()
    return scoped if scoped is not None else root_data_dir()


def user_data_dir(user_id: int) -> Path:
    return root_data_dir() / "users" / str(user_id)


def set_user_scope(user_dir: Path, *, allow_env: bool = False, user_id: int | None = None):
    """Scope storage and LLM settings to one authenticated user."""
    path = Path(user_dir)
    _ensure_dir(path)
    return (
        _current_user_dir.set(path),
        _env_settings_allowed.set(bool(allow_env)),
        _current_user_id.set(int(user_id) if user_id is not None else None),
    )


def reset_user_scope(tokens) -> None:
    user_token, env_token, id_token = tokens
    _current_user_dir.reset(user_token)
    _env_settings_allowed.reset(env_token)
    _current_user_id.reset(id_token)


def current_user_id() -> int | None:
    """Return the authenticated user id for the current request, if any."""
    return _current_user_id.get()


def env_settings_allowed() -> bool:
    return _env_settings_allowed.get()


def migrate_legacy_data(user_id: int) -> bool:
    """Copy pre-multi-user settings/workflows into a new owner directory."""
    target = user_data_dir(user_id)
    _ensure_dir(target)
    imported = False
    legacy_settings = root_data_dir() / "settings.json"
    target_settings = target / "settings.json"
    if legacy_settings.is_file() and not target_settings.exists():
        shutil.copy2(legacy_settings, target_settings)
        try:
            os.chmod(target_settings, 0o600)
        except OSError:
            pass
        imported = True
    legacy_workflows = root_data_dir() / "workflows"
    if legacy_workflows.is_dir():
        target_workflows = target / "workflows"
        _ensure_dir(target_workflows)
        for source in legacy_workflows.glob("*.json"):
            destination = target_workflows / source.name
            if not destination.exists():
                shutil.copy2(source, destination)
                try:
                    os.chmod(destination, 0o600)
                except OSError:
                    pass
                imported = True
    return imported


def settings_path() -> Path:
    return data_dir() / "settings.json"


def workflows_dir() -> Path:
    return data_dir() / "workflows"


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _write_private_json(path: Path, payload: Any) -> None:
    with _lock_for_path(path):
        _ensure_dir(path.parent)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temp:
                temp_path = Path(temp.name)
                temp.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
                temp.flush()
                os.fsync(temp.fileno())
            try:
                os.chmod(temp_path, 0o600)
            except OSError:
                pass
            os.replace(temp_path, path)
            temp_path = None
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass


def load_saved_settings() -> dict[str, Any]:
    path = settings_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _clean_settings(settings: dict[str, Any]) -> dict[str, Any]:
    return {
        key: settings[key]
        for key in _SETTINGS_KEYS
        if key in settings and settings[key] is not None
    }


def save_saved_settings(settings: dict[str, Any]) -> dict[str, Any]:
    clean = _clean_settings(settings)
    _write_private_json(settings_path(), clean)
    return clean


def load_user_settings(user_id: int) -> dict[str, Any]:
    """Read a user's settings file directly (used for credential migration)."""
    path = user_data_dir(user_id) / "settings.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_user_settings(user_id: int, settings: dict[str, Any]) -> dict[str, Any]:
    clean = _clean_settings(settings)
    _write_private_json(user_data_dir(user_id) / "settings.json", clean)
    return clean


def workflow_safe_id(raw: str) -> str:
    cleaned = _WORKFLOW_ID_RE.sub("_", str(raw)).strip("._-")[:80]
    return cleaned or ("wf_" + uuid.uuid4().hex[:8])


def _record_metadata(record: dict[str, Any], fallback_id: str | None = None) -> dict[str, Any]:
    workflow = record.get("workflow") if isinstance(record.get("workflow"), dict) else {}
    nodes = workflow.get("nodes") if isinstance(workflow.get("nodes"), list) else []
    return {
        "id": record.get("id") or fallback_id,
        "workflow_id": workflow.get("id"),
        "name": workflow.get("name") or workflow.get("id") or "未命名工作流",
        "description": workflow.get("description") or "",
        "node_count": len(nodes),
        "saved_at": record.get("saved_at"),
        "requirement": record.get("requirement") or "",
    }


def list_saved_workflows() -> list[dict[str, Any]]:
    directory = workflows_dir()
    if not directory.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for path in directory.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or not isinstance(record.get("workflow"), dict):
            continue
        records.append(_record_metadata(record, path.stem))
    records.sort(key=lambda item: item.get("saved_at") or "", reverse=True)
    return records


def save_workflow(
    workflow: dict[str, Any], requirement: str = "", layout: dict[str, Any] | None = None
) -> dict[str, Any]:
    if not isinstance(workflow, dict):
        raise ValueError("workflow must be a JSON object")
    validation = validate_workflow(workflow)
    if not validation.is_valid:
        details = "; ".join(
            f"{issue.path or '/'}: {issue.code}" for issue in validation.errors[:5]
        )
        raise ValueError(f"workflow is invalid: {details}")
    workflow_id = workflow.get("id")
    if not isinstance(workflow_id, str) or not workflow_id.strip():
        raise ValueError("workflow must have a non-empty id")
    safe_id = workflow_safe_id(workflow_id)
    record = {
        "id": safe_id,
        "saved_at": _now_iso(),
        "requirement": requirement.strip()[:2000] if isinstance(requirement, str) else "",
        "workflow": workflow,
        "layout": layout if isinstance(layout, dict) else {},
    }
    _write_private_json(workflows_dir() / f"{safe_id}.json", record)
    return _record_metadata(record)


def load_saved_workflow(safe_id: str) -> dict[str, Any] | None:
    if not isinstance(safe_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", safe_id):
        return None
    path = workflows_dir() / f"{safe_id}.json"
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or not isinstance(record.get("workflow"), dict):
        return None
    record.setdefault("id", safe_id)
    return record


def delete_saved_workflow(safe_id: str) -> bool:
    if not isinstance(safe_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", safe_id):
        return False
    path = workflows_dir() / f"{safe_id}.json"
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        return False
    return True
