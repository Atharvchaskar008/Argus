"""GitHub URL validation and repository safety checks.

The host is parsed, never searched for. An earlier version asked whether the
string merely *contained* "github.com" and then regex-searched anywhere in it,
so `https://evil.com/?x=github.com/a/b` was accepted and silently rewritten
into `https://github.com/a/b` -- the user asked for one thing and got another.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit

ALLOWED_HOSTS = {"github.com", "www.github.com"}

# Top-level GitHub paths that are site features, not repositories.
RESERVED_OWNERS = {
    "settings", "features", "about", "pricing", "login", "logout", "join",
    "explore", "topics", "trending", "collections", "events", "sponsors",
    "marketplace", "notifications", "new", "organizations", "orgs", "apps",
    "security", "enterprise", "customer-stories", "readme", "search", "pulls",
    "issues", "codespaces", "dashboard", "account", "contact", "site",
}

_SEGMENT = re.compile(r"^[A-Za-z0-9._-]+$")
_SCP_SYNTAX = re.compile(r"^(?:ssh://)?git@([^:/]+)[:/](.+)$", re.IGNORECASE)


def _clean_segment(value: str) -> str:
    return value.strip().removesuffix(".git")


def validate_github_url(url: str) -> tuple[bool, str, str]:
    """Return ``(is_valid, error_message, normalized_url)``.

    Accepts https/http URLs, scheme-less ``github.com/owner/repo`` and
    ``git@github.com:owner/repo``. Extra path segments (``/tree/main/...``)
    are discarded. Anything not hosted on github.com is rejected outright.
    """
    if not url or not url.strip():
        return False, "repo_url is required", ""

    raw = url.strip()
    if len(raw) > 2048:
        return False, "Repository URL is too long", ""
    if any(ch in raw for ch in ("\x00", "\n", "\r", " ", "\t")):
        return False, "Repository URL contains invalid characters", ""

    # git@github.com:owner/repo(.git)
    if (scp := _SCP_SYNTAX.match(raw)):
        host, path = scp.group(1).lower(), scp.group(2)
    else:
        candidate = raw if "://" in raw else f"https://{raw}"
        parts = urlsplit(candidate)
        if parts.scheme not in ("http", "https"):
            return False, "Only http and https URLs are supported", ""
        # Drop any userinfo so `https://github.com@evil.com/...` cannot pass.
        host = (parts.hostname or "").lower()
        path = parts.path

    if not host:
        return False, "Could not read a host from that URL", ""
    if host not in ALLOWED_HOSTS:
        return False, "Only GitHub repositories are supported", ""

    segments = [s for s in path.split("/") if s]
    if len(segments) < 2:
        return False, "URL must be in the format https://github.com/owner/repo", ""

    owner = _clean_segment(segments[0])
    repo = _clean_segment(segments[1])

    if not owner or not repo:
        return False, "URL must be in the format https://github.com/owner/repo", ""
    if not _SEGMENT.match(owner) or not _SEGMENT.match(repo):
        return False, "Owner and repository names contain invalid characters", ""
    if owner.lower() in RESERVED_OWNERS:
        return False, f"'{owner}' is a GitHub site section, not a repository owner", ""
    if owner in (".", "..") or repo in (".", ".."):
        return False, "URL must be in the format https://github.com/owner/repo", ""

    return True, "", f"https://github.com/{owner}/{repo}"


def check_repo_size(repo_path: str, max_files: int) -> tuple[bool, str]:
    """Refuse trees that are too large to analyse in reasonable time."""
    root = Path(repo_path).resolve()
    skip = {
        ".git", "__pycache__", "node_modules", ".venv", "venv", "dist",
        "build", "target", "vendor", ".next", "coverage",
    }
    count = 0
    for path in root.rglob("*"):
        if any(part in skip for part in path.parts):
            continue
        if path.is_file():
            count += 1
            if count > max_files:
                return False, f"Repository exceeds the {max_files} file limit"
    return True, ""
