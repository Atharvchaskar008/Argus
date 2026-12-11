"""Safe ingestion of user-supplied source trees.

Two upload shapes are accepted:

* a single ``.zip`` archive, extracted member by member;
* a set of loose files carrying their relative path (what a browser's
  directory picker produces).

Both paths run through :func:`safe_relative_path`, which rejects absolute
paths, parent traversal, drive letters, NUL bytes and reserved Windows names,
so an archive can never write outside its own workspace (zip slip).
Everything is bounded: total bytes, file count, per-file bytes and, for
archives, the decompressed-to-compressed ratio (zip bombs).
"""

from __future__ import annotations

import re
import shutil
import unicodedata
import uuid
import zipfile
from pathlib import Path, PurePosixPath

from backend.config import UPLOADS_DIR

MAX_UPLOAD_BYTES = 60 * 1024 * 1024        # 60 MB per upload
MAX_UPLOAD_FILES = 5_000
MAX_MEMBER_BYTES = 4 * 1024 * 1024         # 4 MB per file
MAX_COMPRESSION_RATIO = 120                # guards against zip bombs

# Mirrors the parser's skip list: these never carry first-party source.
SKIP_PARTS = {
    ".git", ".hg", ".svn", "__pycache__", "node_modules", ".venv", "venv",
    "env", "dist", "build", ".next", ".nuxt", "out", "target", "vendor",
    "coverage", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
    "site-packages", ".gradle", ".idea", ".vscode", "bower_components",
    ".terraform", "Pods", ".dart_tool", ".cache", ".parcel-cache",
}

# Binary and media payloads: nothing here is parsed, so refuse the bytes.
SKIP_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".svg", ".avif",
    ".mp3", ".mp4", ".mov", ".avi", ".mkv", ".wav", ".flac", ".ogg", ".webm",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".jar", ".war",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".dat", ".db", ".sqlite",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".pyc", ".pyo", ".class", ".o", ".a", ".obj", ".pdb",
    ".lock", ".pack", ".idx",
}

_WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}

_UNSAFE_CHARS = re.compile(r'[\x00-\x1f<>:"|?*]')


class UploadRejected(Exception):
    """Raised when an upload violates a safety limit."""


def safe_relative_path(raw: str) -> PurePosixPath | None:
    """Normalise an untrusted path, or return ``None`` if it must be skipped.

    Returns a relative POSIX path guaranteed to stay inside its workspace.
    """
    if not raw:
        return None

    candidate = unicodedata.normalize("NFC", raw).replace("\\", "/").strip()
    if not candidate:
        return None

    # Strip Windows drive letters and UNC prefixes, then any leading slashes,
    # before the character check (which rejects a stray ':' anywhere else).
    candidate = re.sub(r"^[A-Za-z]:", "", candidate)
    candidate = candidate.lstrip("/")
    if not candidate or _UNSAFE_CHARS.search(candidate):
        return None

    parts: list[str] = []
    for part in candidate.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None  # refuse traversal outright rather than silently folding it
        if part in SKIP_PARTS:
            return None
        if part.rstrip(". ") == "":
            return None
        if part.split(".")[0].lower() in _WINDOWS_RESERVED:
            return None
        parts.append(part)

    if not parts:
        return None

    path = PurePosixPath(*parts)
    if path.suffix.lower() in SKIP_SUFFIXES:
        return None
    return path


def _workspace(slug: str) -> Path:
    return UPLOADS_DIR / slug


def new_workspace() -> tuple[str, Path]:
    """Create an empty, uniquely named directory for one upload."""
    slug = f"upload_{uuid.uuid4().hex[:12]}"
    target = _workspace(slug)
    target.mkdir(parents=True, exist_ok=False)
    return slug, target


def _resolve_within(root: Path, relative: PurePosixPath) -> Path:
    """Join and verify the result is still inside ``root``."""
    destination = (root / Path(relative)).resolve()
    if not destination.is_relative_to(root.resolve()):
        raise UploadRejected("Upload contained a path escaping its workspace")
    return destination


def extract_zip(archive, root: Path) -> dict:
    """Extract a zip archive into ``root`` under all safety limits."""
    written = 0
    total = 0
    skipped = 0

    try:
        with zipfile.ZipFile(archive) as bundle:
            members = bundle.infolist()
            if len(members) > MAX_UPLOAD_FILES * 4:
                raise UploadRejected(
                    f"Archive lists {len(members)} entries; limit is {MAX_UPLOAD_FILES * 4}"
                )

            declared = sum(m.file_size for m in members)
            compressed = sum(m.compress_size for m in members) or 1
            if declared > MAX_UPLOAD_BYTES * 4:
                raise UploadRejected("Archive is too large once decompressed")
            # Only treat a high ratio as hostile when the payload is also big in
            # absolute terms: a small, highly repetitive fixture is legitimate.
            if declared > MAX_UPLOAD_BYTES and declared / compressed > MAX_COMPRESSION_RATIO:
                raise UploadRejected("Archive compression ratio looks like a zip bomb")

            for member in members:
                if member.is_dir():
                    continue
                relative = safe_relative_path(member.filename)
                if relative is None:
                    skipped += 1
                    continue
                if member.file_size > MAX_MEMBER_BYTES:
                    skipped += 1
                    continue
                if written >= MAX_UPLOAD_FILES:
                    skipped += 1
                    continue
                if total + member.file_size > MAX_UPLOAD_BYTES:
                    skipped += 1
                    continue

                destination = _resolve_within(root, relative)
                destination.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(member) as src, open(destination, "wb") as dst:
                    shutil.copyfileobj(src, dst, length=64 * 1024)
                written += 1
                total += destination.stat().st_size
    except zipfile.BadZipFile as exc:
        raise UploadRejected("That file is not a readable .zip archive") from exc

    if not written:
        raise UploadRejected("No analysable source files were found in the archive")
    return {"files": written, "bytes": total, "skipped": skipped}


def store_files(entries, root: Path) -> dict:
    """Materialise loose uploaded files, honouring their relative paths.

    ``entries`` yields ``(relative_path, werkzeug_file_storage)`` pairs.
    """
    written = 0
    total = 0
    skipped = 0

    for raw_path, storage in entries:
        relative = safe_relative_path(raw_path or getattr(storage, "filename", ""))
        if relative is None:
            skipped += 1
            continue
        if written >= MAX_UPLOAD_FILES:
            skipped += 1
            continue

        destination = _resolve_within(root, relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        storage.save(destination)

        size = destination.stat().st_size
        if size > MAX_MEMBER_BYTES or total + size > MAX_UPLOAD_BYTES:
            destination.unlink(missing_ok=True)
            skipped += 1
            continue

        written += 1
        total += size

    if not written:
        raise UploadRejected("No analysable source files were found in that folder")
    return {"files": written, "bytes": total, "skipped": skipped}


def discard_workspace(slug: str) -> bool:
    """Delete an upload workspace. Only accepts slugs this module creates."""
    if not re.fullmatch(r"upload_[0-9a-f]{12}", slug or ""):
        return False
    target = _workspace(slug)
    if not target.exists():
        return False
    shutil.rmtree(target, ignore_errors=True)
    return not target.exists()


def prune_workspaces(max_age_seconds: int, keep_slug: str | None = None) -> int:
    """Delete upload workspaces older than ``max_age_seconds``."""
    import time

    cutoff = time.time() - max_age_seconds
    removed = 0
    if not UPLOADS_DIR.exists():
        return 0
    for path in UPLOADS_DIR.iterdir():
        if not path.is_dir() or path.name == keep_slug:
            continue
        try:
            if path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    return removed
