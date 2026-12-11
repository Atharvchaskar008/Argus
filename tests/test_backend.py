"""API tests for the Argus server.

These never touch the network. `run_analysis` is replaced with a no-op for the
whole module, so posting to /analyze exercises validation, rate limiting,
ownership and queueing without cloning anything. The previous version of this
file fired eleven real analyses of pallets/flask on every run.
"""

import io
import zipfile

import pytest

import backend.server as server
from backend.core import snapshot
from backend.server import app


class _InlinePool:
    """Runs submitted work immediately, so tests do not race the thread pool."""

    def submit(self, fn, *args, **kwargs):
        fn(*args, **kwargs)
        return None


@pytest.fixture(autouse=True)
def no_real_analysis(monkeypatch):
    """Record pipeline calls instead of running them, synchronously."""
    calls = []

    def fake(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(server, "run_analysis", fake)
    monkeypatch.setattr(server, "_analysis_pool", _InlinePool())
    return calls


@pytest.fixture(autouse=True)
def fresh_rate_limiter():
    import backend.core.rate_limiter as rl
    rl._buckets.clear()
    yield
    rl._buckets.clear()


@pytest.fixture
def client():
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def _other_client():
    """A second client with its own cookie jar, i.e. a different visitor."""
    return app.test_client()


def _zip_bytes(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    buf.seek(0)
    return buf


# --- health and basics -------------------------------------------------------

def test_health(client):
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json["status"] == "ok"


def test_sessions_list_is_a_list(client):
    res = client.get("/sessions")
    assert res.status_code == 200
    assert isinstance(res.json, list)


# --- /analyze validation -----------------------------------------------------

def test_analyze_requires_url(client):
    assert client.post("/analyze", json={}).status_code == 400


@pytest.mark.parametrize("bad", [
    "https://notgithub.com/foo",
    "https://github.com",
    "not a url",
    "http://localhost:8000/a/b",
    "https://evil.com/?x=github.com/a/b",
])
def test_analyze_rejects_bad_urls(client, bad):
    assert client.post("/analyze", json={"repo_url": bad}).status_code == 400


def test_analyze_accepts_valid_url_and_queues_once(client, no_real_analysis):
    res = client.post("/analyze", json={"repo_url": "https://github.com/pallets/flask"})
    assert res.status_code == 202
    assert "session_id" in res.json
    assert len(no_real_analysis) == 1
    snapshot.delete_session(res.json["session_id"])


def test_analyze_normalises_url_before_use(client, no_real_analysis):
    res = client.post("/analyze", json={"repo_url": "https://github.com/pallets/flask.git/"})
    assert res.status_code == 202
    assert no_real_analysis[0][0][1] == "https://github.com/pallets/flask"
    snapshot.delete_session(res.json["session_id"])


def test_session_ids_are_not_trivially_guessable(client):
    res = client.post("/analyze", json={"repo_url": "https://github.com/pallets/flask"})
    sid = res.json["session_id"]
    assert len(sid) >= 16
    snapshot.delete_session(sid)


# --- rate limiting -----------------------------------------------------------

def test_analyze_rate_limit(client):
    payload = {"repo_url": "https://github.com/pallets/flask"}
    created = []
    for _ in range(10):
        res = client.post("/analyze", json=payload)
        if res.status_code == 202:
            created.append(res.json["session_id"])
    assert client.post("/analyze", json=payload).status_code == 429
    for sid in created:
        snapshot.delete_session(sid)


def test_rate_limit_is_per_forwarded_client(client):
    """Behind a proxy each client is identified by X-Forwarded-For, so one busy
    caller must not exhaust the budget for everyone else."""
    for _ in range(10):
        client.post("/analyze", json={}, headers={"X-Forwarded-For": "203.0.113.1"})

    blocked = client.post("/analyze", json={}, headers={"X-Forwarded-For": "203.0.113.1"})
    other = client.post("/analyze", json={}, headers={"X-Forwarded-For": "203.0.113.2"})
    assert blocked.status_code == 429
    assert other.status_code == 400  # reached validation, so it was not limited


def test_compare_is_rate_limited(client):
    """/compare starts two clones per call and once had no limiter at all."""
    body = {"repos": ["https://github.com/a/b", "https://github.com/c/d"]}
    seen = []
    for _ in range(4):
        res = client.post("/compare", json=body)
        if res.status_code == 202:
            seen.extend(res.json["session_ids"])
    assert client.post("/compare", json=body).status_code == 429
    for sid in seen:
        snapshot.delete_session(sid)


def test_chat_requires_a_query(client):
    assert client.post("/chat", json={}).status_code == 400


# --- session ownership -------------------------------------------------------

def test_sessions_are_private_to_their_creator(client):
    res = client.post("/analyze", json={"repo_url": "https://github.com/pallets/flask"})
    sid = res.json["session_id"]
    try:
        assert client.get(f"/session/{sid}").status_code == 200

        stranger = _other_client()
        assert stranger.get(f"/session/{sid}").status_code == 404
        assert stranger.get(f"/report/{sid}").status_code == 404
        assert stranger.get(f"/export/{sid}").status_code == 404
        assert stranger.delete(f"/session/{sid}").status_code == 404
        # Still there: the stranger's delete was refused, not silently applied.
        assert snapshot.get_session(sid) is not None

        assert sid not in [s["id"] for s in stranger.get("/sessions").json]
        assert sid in [s["id"] for s in client.get("/sessions").json]
    finally:
        snapshot.delete_session(sid)


def test_session_payload_never_exposes_owner_or_local_path(client):
    res = client.post("/analyze", json={"repo_url": "https://github.com/pallets/flask"})
    sid = res.json["session_id"]
    try:
        body = client.get(f"/session/{sid}").json
        assert "owner" not in body
        assert "repo_path" not in body
    finally:
        snapshot.delete_session(sid)


def test_unknown_session_is_404(client):
    assert client.get("/session/doesnotexist123").status_code == 404
    assert client.get("/export/doesnotexist123").status_code == 404


def test_malformed_session_id_is_rejected_not_crashed(client):
    for bad in ["..", "a", "with space", "%2e%2e"]:
        assert client.get(f"/session/{bad}").status_code in (404, 400)


def test_stream_of_foreign_session_is_denied(client):
    res = client.post("/analyze", json={"repo_url": "https://github.com/pallets/flask"})
    sid = res.json["session_id"]
    try:
        body = _other_client().get(f"/stream/{sid}").get_data(as_text=True)
        assert "session not found" in body
    finally:
        snapshot.delete_session(sid)


def test_stream_unknown_session_reports_not_found(client):
    body = client.get("/stream/unknownsession1").get_data(as_text=True)
    assert "session not found" in body


# --- auth --------------------------------------------------------------------

def test_auth_user_unauthenticated(client):
    res = client.get("/auth/user")
    assert res.status_code == 200
    assert res.json["authenticated"] is False
    assert res.json["user"] is None


def test_auth_repos_unauthorized(client):
    assert client.get("/auth/repos").status_code == 401


def test_auth_logout(client):
    res = client.post("/auth/logout")
    assert res.status_code == 200
    assert res.json["authenticated"] is False


def test_oauth_callback_rejects_missing_state(client):
    """Without state verification an attacker can bind their GitHub account to
    a victim's session."""
    res = client.get("/auth/github/callback?code=abc123", follow_redirects=False)
    assert res.status_code in (301, 302)
    assert "state_mismatch" in res.headers["Location"]


def test_oauth_callback_rejects_wrong_state(client):
    with client.session_transaction() as sess:
        sess["oauth_state"] = "the-real-state"
    res = client.get("/auth/github/callback?code=abc&state=forged", follow_redirects=False)
    assert "state_mismatch" in res.headers["Location"]


# --- folder / archive upload -------------------------------------------------

def test_upload_zip_is_accepted_and_queued(client, no_real_analysis):
    archive = _zip_bytes({
        "proj/main.py": b"import os\n\ndef run():\n    return os.getcwd()\n",
        "proj/util.py": b"def helper():\n    return 1\n",
    })
    res = client.post(
        "/analyze/upload",
        data={"archive": (archive, "proj.zip")},
        content_type="multipart/form-data",
    )
    assert res.status_code == 202, res.get_data(as_text=True)
    assert res.json["files"] == 2
    assert res.json["name"] == "proj"

    kwargs = no_real_analysis[0][1]
    assert kwargs["source_type"] == "upload"
    assert kwargs["repo_path"]
    snapshot.delete_session(res.json["session_id"])


def test_upload_loose_files_preserve_their_folder_paths(client, no_real_analysis):
    res = client.post(
        "/analyze/upload",
        data={
            "files": [
                (io.BytesIO(b"print(1)\n"), "a.py"),
                (io.BytesIO(b"print(2)\n"), "b.py"),
            ],
            "paths": ["myapp/a.py", "myapp/pkg/b.py"],
        },
        content_type="multipart/form-data",
    )
    assert res.status_code == 202, res.get_data(as_text=True)
    assert res.json["files"] == 2
    assert res.json["name"] == "myapp"
    snapshot.delete_session(res.json["session_id"])


def test_upload_requires_a_payload(client):
    res = client.post("/analyze/upload", data={}, content_type="multipart/form-data")
    assert res.status_code == 400


def test_upload_rejects_non_zip_archive(client):
    res = client.post(
        "/analyze/upload",
        data={"archive": (io.BytesIO(b"not a zip"), "notes.txt")},
        content_type="multipart/form-data",
    )
    assert res.status_code == 400
    assert "zip" in res.json["error"].lower()


def test_upload_rejects_archive_without_source(client):
    archive = _zip_bytes({"photo.jpg": b"\xff\xd8\xff", "node_modules/x.js": b"junk"})
    res = client.post(
        "/analyze/upload",
        data={"archive": (archive, "assets.zip")},
        content_type="multipart/form-data",
    )
    assert res.status_code == 400


def test_upload_does_not_escape_its_workspace(client, no_real_analysis):
    archive = _zip_bytes({
        "../../pwned.py": b"owned\n",
        "ok/real.py": b"x = 1\n",
    })
    res = client.post(
        "/analyze/upload",
        data={"archive": (archive, "hostile.zip")},
        content_type="multipart/form-data",
    )
    assert res.status_code == 202
    assert res.json["files"] == 1
    assert res.json["skipped"] == 1

    workspace = no_real_analysis[0][1]["repo_path"]
    import pathlib
    written = {p.name for p in pathlib.Path(workspace).rglob("*") if p.is_file()}
    assert written == {"real.py"}
    snapshot.delete_session(res.json["session_id"])


def test_upload_is_rate_limited(client):
    for _ in range(6):
        client.post("/analyze/upload", data={}, content_type="multipart/form-data")
    res = client.post("/analyze/upload", data={}, content_type="multipart/form-data")
    assert res.status_code == 429


# --- URL validation ----------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("https://github.com/pallets/flask", "https://github.com/pallets/flask"),
    ("http://github.com/pallets/flask", "https://github.com/pallets/flask"),
    ("https://www.github.com/pallets/flask", "https://github.com/pallets/flask"),
    ("github.com/pallets/flask", "https://github.com/pallets/flask"),
    ("https://github.com/pallets/flask.git", "https://github.com/pallets/flask"),
    ("https://github.com/pallets/flask/tree/main/src", "https://github.com/pallets/flask"),
    ("git@github.com:pallets/flask.git", "https://github.com/pallets/flask"),
])
def test_url_normalisation(raw, expected):
    from backend.github.repo_validate import validate_github_url
    ok, err, normalized = validate_github_url(raw)
    assert ok, err
    assert normalized == expected


@pytest.mark.parametrize("hostile", [
    "https://evil.com/?x=github.com/a/b",      # host is evil.com
    "https://github.com@evil.com/a/b",         # userinfo trick
    "https://notgithub.com/a/b",
    "https://github.com.evil.com/a/b",
    "ftp://github.com/a/b",
    "file:///etc/passwd",
    "https://github.com/settings/profile",     # site section, not a repo
    "https://github.com/onlyowner",
    "",
])
def test_url_validation_rejects_non_repositories(hostile):
    from backend.github.repo_validate import validate_github_url
    ok, _, _ = validate_github_url(hostile)
    assert ok is False
