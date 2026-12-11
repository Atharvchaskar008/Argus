"""Session snapshot persistence for SSE transport."""

import json
import os
import re
import threading
import time
from datetime import datetime, timezone

from backend.config import OUTPUTS_DIR

SESSION_MAX_AGE_SECONDS = int(os.getenv("SESSION_MAX_AGE_HOURS", "24")) * 3600

_lock = threading.Lock()


_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


def valid_session_id(session_id: str) -> bool:
    return bool(session_id and _ID_RE.match(session_id))


def _path(session_id: str):
    """Resolve a session file, refusing anything that is not a plain id.

    Defence in depth: the id reaches the filesystem, so it must never be able
    to carry separators or traversal even if a caller forgets to validate.
    """
    if not valid_session_id(session_id):
        raise ValueError(f"invalid session id: {session_id!r}")
    return OUTPUTS_DIR / f"{session_id}_live.json"


def _ts() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S")


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_session(session_id: str) -> dict:
    return {
        "id": session_id,
        "status": "queued",
        "lifecycle": "queued",
        "agents": {},
        "logs": [],
        "github": {},
        "graph": {"nodes": [], "edges": []},
        "findings": [],
        "fixes": [],
        "impact": {},
        "summary": {},
        "approvals": [],
        "code_quality": {},
        "recommendations": [],
        "readme": {},
        "maintainability": {},
        "structure": {},
        "contributors": [],
        "cve_findings": [],
        "progress": 0,
        "created_at": _iso(),
        "updated_at": _iso(),
    }


def init_session(
    session_id: str,
    repo_url: str,
    execution_mode: str,
    owner: str = "",
    source_type: str = "github",
) -> None:
    with _lock:
        s = _default_session(session_id)
        s["repo_url"] = repo_url
        s["execution_mode"] = execution_mode
        s["owner"] = owner
        s["source_type"] = source_type
        _write_file(session_id, s)


def get_session(session_id: str) -> dict | None:
    if not valid_session_id(session_id):
        return None
    with _lock:
        path = _path(session_id)
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return None
    return None


def _read(session_id: str) -> dict:
    path = _path(session_id)
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return _default_session(session_id)


def merge_session(session_id: str, patch: dict) -> None:
    with _lock:
        base = _read(session_id)
        for key, val in patch.items():
            if key == "agents" and isinstance(val, dict):
                base.setdefault("agents", {}).update(val)
            elif key == "logs" and isinstance(val, list):
                base.setdefault("logs", []).extend(val)
            else:
                base[key] = val
        base["updated_at"] = _iso()
        _write_file(session_id, base)


def set_lifecycle(session_id: str, lifecycle: str, progress: int | None = None) -> None:
    patch = {"lifecycle": lifecycle, "status": lifecycle}
    if progress is not None:
        patch["progress"] = progress
    merge_session(session_id, patch)


def emit_log(session_id: str, message: str, level: str = "info", agent: str = "") -> None:
    with _lock:
        base = _read(session_id)
        entry = {
            "ts": _ts(),
            "message": message,
            "level": level,
            "agent": agent,
            "display": f"[{_ts()}] {message}",
        }
        base.setdefault("logs", []).append(entry)
        base["updated_at"] = _iso()
        _write_file(session_id, base)


def emit_agent(session_id: str, name: str, state: str, last_action: str = "") -> None:
    merge_session(
        session_id,
        {"agents": {name: {"name": name, "state": state, "last_action": last_action}}},
    )


def emit_progress(session_id: str, percent: int) -> None:
    merge_session(session_id, {"progress": min(100, max(0, percent))})


def finalize_session(session_id: str, status: str) -> None:
    merge_session(session_id, {"status": status, "lifecycle": status, "progress": 100})


def _write_file(session_id: str, data: dict) -> None:
    path = _path(session_id)
    export = {k: v for k, v in data.items() if not str(k).startswith("_")}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(export, indent=2), encoding="utf-8")
    tmp.replace(path)  # atomic swap: a reader never sees a half-written file


def public_view(data: dict) -> dict:
    """Strip server-only fields before sending a session to a client."""
    return {k: v for k, v in data.items() if k not in ("owner", "repo_path")}


def list_sessions() -> list[dict]:
    """Scan OUTPUTS_DIR for *_live.json session files and return metadata."""
    sessions = []
    with _lock:
        for p in OUTPUTS_DIR.glob("*_live.json"):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                sessions.append({
                    "id": data.get("id"),
                    "status": data.get("status"),
                    "repo_url": data.get("repo_url"),
                })
            except Exception:
                pass
    return sessions


def cleanup_old_sessions() -> int:
    """Delete session files older than SESSION_MAX_AGE_SECONDS. Returns count deleted."""
    deleted = 0
    cutoff = time.time() - SESSION_MAX_AGE_SECONDS
    for p in OUTPUTS_DIR.glob("*_live.json"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                deleted += 1
        except OSError:
            pass
    return deleted


def get_session_summary(session_id: str) -> dict | None:
    """Lightweight read — returns only status/progress/repo_url, not full logs."""
    s = get_session(session_id)
    if not s:
        return None
    return {
        "id": session_id,
        "status": s.get("status"),
        "progress": s.get("progress", 0),
        "repo_url": s.get("repo_url"),
        "created_at": s.get("created_at"),
        "updated_at": s.get("updated_at"),
    }


def delete_session(session_id: str) -> bool:
    if not valid_session_id(session_id):
        return False
    with _lock:
        path = _path(session_id)
        if path.exists():
            try:
                path.unlink()
                return True
            except OSError:
                pass
    return False


def export_report(session_id: str) -> dict | None:
    s = get_session(session_id)
    if not s:
        return None
    s["report_metadata"] = {
        "exported_at": _iso(),
        "version": "1.0",
        "tool": "Argus",
        "total_findings": len(s.get("findings", [])),
        "total_fixes": len(s.get("fixes", [])),
        "overall_grade": s.get("code_quality", {}).get("grade", "N/A"),
    }
    return s

