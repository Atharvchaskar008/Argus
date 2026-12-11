"""Clone GitHub repositories for analysis.

Caching rule, and the reason for it: an anonymous clone of a public repository
is shared between sessions under a TTL, because the content is public anyway.
A clone made **with a user's OAuth token** is never shared and never cached --
it goes to a per-session directory that the caller deletes afterwards. Sharing
those would let one user read a private repository they cannot access, simply
by asking Argus to analyse the same owner/name.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from backend.config import CLONE_CACHE_TTL_SECONDS, CLONE_TIMEOUT_SEC, REPOS_DIR

log = logging.getLogger("argus.cloner")

_SLUG_SAFE = re.compile(r"[^\w.-]")


def _repo_slug(url: str) -> str:
    cleaned = url.rstrip("/").removesuffix(".git")
    match = re.search(r"github\.com[:/]+([^/]+)/([^/]+)", cleaned)
    if match:
        return _SLUG_SAFE.sub("_", f"{match.group(1)}_{match.group(2)}")
    return _SLUG_SAFE.sub("_", cleaned)[-80:]


def _is_fresh(path: Path) -> bool:
    try:
        return (time.time() - path.stat().st_mtime) < CLONE_CACHE_TTL_SECONDS
    except OSError:
        return False


def _authenticated_url(repo_url: str, token: str) -> str:
    cleaned = repo_url.rstrip("/").removesuffix(".git")
    match = re.search(r"github\.com[:/]+([^/]+)/([^/]+)", cleaned)
    if not match:
        return repo_url
    return f"https://x-access-token:{token}@github.com/{match.group(1)}/{match.group(2)}.git"


def _redact(text: str, token: str | None) -> str:
    return text.replace(token, "[REDACTED]") if token else text


def clone_repo(repo_url: str, token: str | None = None) -> dict:
    """Clone a repository and return ``{success, path, slug, cached, private}``.

    When ``token`` is set the clone is private to this call: unique directory,
    no cache read, no cache write, and ``ephemeral`` is True so the caller
    knows to delete it.
    """
    slug = _repo_slug(repo_url)
    private = bool(token)

    if private:
        target = REPOS_DIR / f"private_{uuid.uuid4().hex[:12]}_{slug}"
    else:
        target = REPOS_DIR / slug
        if (target / ".git").exists():
            if _is_fresh(target):
                return {
                    "success": True, "path": str(target), "slug": slug,
                    "cached": True, "ephemeral": False,
                }
            # Stale: a repository can change, so start clean rather than serve
            # a month-old tree as current analysis.
            shutil.rmtree(target, ignore_errors=True)

    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(target, ignore_errors=True)

    clone_url = _authenticated_url(repo_url, token) if private else repo_url
    cmd = [
        "git", "-c", "credential.helper=", "-c", "core.askPass=",
        "clone", "--depth", "1", "--single-branch", "--no-tags",
        clone_url, str(target),
    ]

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=CLONE_TIMEOUT_SEC, env={"GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired:
        shutil.rmtree(target, ignore_errors=True)
        return {
            "success": False, "path": "", "slug": slug, "ephemeral": private,
            "error": f"Clone timed out after {CLONE_TIMEOUT_SEC}s. The repository may be too large.",
        }
    except OSError as exc:
        shutil.rmtree(target, ignore_errors=True)
        return {
            "success": False, "path": "", "slug": slug, "ephemeral": private,
            "error": f"git is unavailable on this host: {exc}",
        }

    if result.returncode != 0:
        shutil.rmtree(target, ignore_errors=True)
        message = _redact(result.stderr or result.stdout or "unknown git error", token)
        return {
            "success": False, "path": "", "slug": slug,
            "ephemeral": private, "error": message.strip()[:500],
        }

    # Drop .git: nothing downstream reads history, and it is often most of the bytes.
    shutil.rmtree(target / ".git", ignore_errors=True)

    return {
        "success": True, "path": str(target), "slug": slug,
        "cached": False, "ephemeral": private,
    }


def discard_clone(path: str) -> bool:
    """Delete an ephemeral clone. Refuses anything outside REPOS_DIR."""
    if not path:
        return False
    try:
        target = Path(path).resolve()
        if not target.is_relative_to(REPOS_DIR.resolve()) or target == REPOS_DIR.resolve():
            return False
        shutil.rmtree(target, ignore_errors=True)
        return not target.exists()
    except OSError:
        return False


def prune_clones(max_age_seconds: int) -> int:
    """Delete cached clones older than ``max_age_seconds``."""
    cutoff = time.time() - max_age_seconds
    removed = 0
    if not REPOS_DIR.exists():
        return 0
    for path in REPOS_DIR.iterdir():
        if not path.is_dir():
            continue
        try:
            if path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    return removed
