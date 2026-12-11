"""Safety tests for untrusted upload handling."""

import io
import os
import pathlib
import zipfile

import pytest

from backend.core import uploads
from backend.core.uploads import MAX_MEMBER_BYTES, UploadRejected, safe_relative_path


# --- path sanitisation -------------------------------------------------------

@pytest.mark.parametrize("hostile", [
    "../../../etc/passwd",
    r"..\..\windows\system32\drivers\etc\hosts",
    "foo/../../bar.py",
    "src/\x00evil.py",
    "nul",
    "CON.py",
    "com1/x.py",
    "",
    "   ",
    "node_modules/left-pad/index.js",
    ".git/config",
    "build/output.js",
    "assets/logo.png",
    "vendor/lib.go",
])
def test_rejects_hostile_or_ignored_paths(hostile):
    assert safe_relative_path(hostile) is None


@pytest.mark.parametrize("absolute,contained", [
    ("/etc/shadow", "etc/shadow"),
    ("C:/Windows/System32/config/SAM", "Windows/System32/config/SAM"),
    ("//server/share/app.py", "server/share/app.py"),
])
def test_absolute_paths_are_neutralised_into_the_workspace(absolute, contained):
    """Leading slashes and drive letters are stripped, never honoured."""
    assert str(safe_relative_path(absolute)) == contained


@pytest.mark.parametrize("ok,expected", [
    ("src/app.py", "src/app.py"),
    ("./src/app.py", "src/app.py"),
    ("a/b/c/deep.ts", "a/b/c/deep.ts"),
    ("README.md", "README.md"),
    ("my-project/main.go", "my-project/main.go"),
])
def test_accepts_normal_paths(ok, expected):
    assert str(safe_relative_path(ok)) == expected


# --- archive extraction ------------------------------------------------------

def _zip_bytes(members: dict[str, bytes]) -> io.BytesIO:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    buf.seek(0)
    return buf


def test_extract_writes_only_safe_members(tmp_path):
    archive = _zip_bytes({
        "proj/main.py": b"print('hi')\n",
        "proj/util.py": b"def f():\n    return 1\n",
        "../escape.py": b"owned",
        "proj/node_modules/pkg/index.js": b"junk",
        "proj/logo.png": b"\x89PNG binary",
    })
    stats = uploads.extract_zip(archive, tmp_path)

    written = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    assert written == ["proj/main.py", "proj/util.py"]
    assert stats["files"] == 2
    assert stats["skipped"] == 3
    # Nothing landed outside the workspace.
    assert not (tmp_path.parent / "escape.py").exists()


def test_zip_slip_via_absolute_member_is_contained(tmp_path):
    archive = _zip_bytes({"/tmp/evil.py": b"x", "ok/fine.py": b"y"})
    uploads.extract_zip(archive, tmp_path)
    files = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}
    # The absolute member is rewritten as relative, so it stays inside tmp_path.
    assert files == {"tmp/evil.py", "ok/fine.py"}
    assert not pathlib.Path("/tmp/evil.py").exists()


def test_rejects_zip_bomb_by_ratio(tmp_path):
    # Declares far more than the total budget and compresses absurdly well.
    archive = _zip_bytes({"big.py": b"A" * 80_000_000})
    with pytest.raises(UploadRejected, match="zip bomb"):
        uploads.extract_zip(archive, tmp_path)


def test_rejects_archive_with_no_source(tmp_path):
    archive = _zip_bytes({"photo.jpg": b"\xff\xd8\xff", "node_modules/a.js": b"x"})
    with pytest.raises(UploadRejected, match="No analysable source"):
        uploads.extract_zip(archive, tmp_path)


def test_rejects_non_zip(tmp_path):
    with pytest.raises(UploadRejected, match="not a readable"):
        uploads.extract_zip(io.BytesIO(b"this is not a zip"), tmp_path)


def test_oversized_member_is_skipped(tmp_path):
    big = b"x = 1\n" * 900_000          # ~5.4 MB of low-entropy but valid source
    archive = _zip_bytes({"huge.py": big, "small.py": b"ok\n"})
    stats = uploads.extract_zip(archive, tmp_path)
    assert stats["files"] == 1
    assert (tmp_path / "small.py").exists()
    assert not (tmp_path / "huge.py").exists()


# --- workspace lifecycle -----------------------------------------------------

def test_workspace_roundtrip():
    slug, path = uploads.new_workspace()
    try:
        assert path.is_dir()
        assert slug.startswith("upload_")
    finally:
        assert uploads.discard_workspace(slug)
    assert not path.exists()


@pytest.mark.parametrize("bad", ["", "../../data", "upload_nothex!!!!", "etc", "upload_short"])
def test_discard_refuses_paths_it_did_not_create(bad):
    assert uploads.discard_workspace(bad) is False
