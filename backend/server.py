"""
Argus production API - Flask + SSE + static frontend.
JacCloud-ready: PORT env, CORS, real analysis via orchestrator.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from flask import Flask, Response, jsonify, redirect, request, send_from_directory, session
from flask_cors import CORS
import requests
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from backend.config import (
    CLONE_CACHE_TTL_SECONDS,
    FRONTEND_URL,
    GITHUB_CLIENT_ID,
    GITHUB_CLIENT_SECRET,
    GITHUB_TOKEN,
    MAX_CONCURRENT_ANALYSES,
    PORT,
    SECRET_KEY,
    WORKSPACE_TTL_SECONDS,
)
from backend.orchestrator import answer_query, resolve_approval, run_analysis
from backend.core import snapshot
from backend.core import uploads
from backend.core.uploads import MAX_UPLOAD_BYTES, UploadRejected
from backend.github.repo_cloner import prune_clones
from backend.github.repo_validate import validate_github_url
from backend.core.rate_limiter import allow_request
from backend.llm.provider_registry import registry

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("argus")

# Server-Sent Events separate records with a blank line.
SSE_BREAK = chr(10) + chr(10)

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND = BASE_DIR / "frontend" / "dist"

app = Flask(__name__, static_folder=None)
# Reject oversized bodies at the WSGI layer, before anything is buffered.
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES + (8 * 1024 * 1024)
# Behind a reverse proxy (Render, Docker ingress) trust one hop of X-Forwarded-*,
# so rate limiting sees the real client IP and OAuth callback URLs use https.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = SECRET_KEY
CORS(
    app,
    supports_credentials=True,
    origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        FRONTEND_URL.rstrip("/"),
    ],
)


# Analyses are CPU/IO heavy and clone repositories to disk. An unbounded
# thread per request let any caller fill the disk; this caps concurrency and
# refuses honestly once the queue is full.
_analysis_pool = ThreadPoolExecutor(
    max_workers=MAX_CONCURRENT_ANALYSES, thread_name_prefix="argus-analysis"
)
_MAX_QUEUED = max(4, MAX_CONCURRENT_ANALYSES * 3)
_inflight_lock = threading.Lock()
_inflight = 0


def _submit_analysis(*args, **kwargs) -> bool:
    """Queue an analysis. Returns False when the server is saturated."""
    global _inflight
    with _inflight_lock:
        if _inflight >= _MAX_QUEUED:
            return False
        _inflight += 1

    def _runner():
        global _inflight
        try:
            run_analysis(*args, **kwargs)
        finally:
            with _inflight_lock:
                _inflight -= 1

    _analysis_pool.submit(_runner)
    return True


def _owner_id() -> str:
    """Stable per-browser id, used to scope sessions to their creator."""
    owner = session.get("owner_id")
    if not owner:
        owner = uuid.uuid4().hex
        session["owner_id"] = owner
        session.permanent = True
    return owner


def _owns(record: dict | None) -> bool:
    """True when the caller created this analysis, or it predates ownership."""
    if not record:
        return False
    owner = record.get("owner")
    if not owner:
        return True  # sessions created before ownership tracking existed
    return hmac.compare_digest(str(owner), _owner_id())


def _load_owned(session_id: str):
    """Return (record, error_response). Hides others' sessions as 404."""
    record = snapshot.get_session(session_id)
    if not record or not _owns(record):
        return None, (jsonify({"error": "session not found"}), 404)
    return record, None


@app.errorhandler(Exception)
def handle_unexpected_error(exc):
    if isinstance(exc, HTTPException):
        response = exc.get_response()
        response.data = json.dumps({"error": exc.description, "status": exc.code})
        response.content_type = "application/json"
        return response

    log.exception("Unhandled server error")
    return jsonify({"error": "Internal server error", "status": 500}), 500


def _derive_phase(session: dict) -> str:
    status = (session.get("status") or "").lower()
    lifecycle = (session.get("lifecycle") or "").lower()
    progress = session.get("progress", 0) or 0

    if status == "completed":
        return "Finalizing report"
    if status == "failed":
        return "Execution interrupted"
    if lifecycle == "cloning":
        return "Cloning repository"
    if lifecycle == "analyzing" and progress < 55:
        return "Analyzing architecture"
    if lifecycle == "analyzing":
        return "Running AI agents"
    if lifecycle == "generating" and progress < 88:
        return "Generating recommendations"
    if lifecycle == "generating":
        return "Finalizing report"
    return "Preparing analysis"


def _active_agents(session: dict) -> list[dict]:
    active = []
    for name, data in (session.get("agents") or {}).items():
        state = data.get("state", "IDLE")
        if state in ("RUNNING", "THINKING", "WAITING"):
            active.append(
                {
                    "name": name,
                    "state": state,
                    "action": data.get("last_action", ""),
                }
            )
    return active


def _public_state(session: dict) -> dict:
    return {
        "status": session.get("status"),
        "lifecycle": session.get("lifecycle"),
        "progress": session.get("progress", 0),
        "phase": _derive_phase(session),
        "active_agents": _active_agents(session),
        "log_count": len(session.get("logs", [])),
        "agents": session.get("agents"),
        "github": session.get("github"),
        "contributors": session.get("contributors"),
        "summary": session.get("summary"),
        "graph": session.get("graph"),
        "findings": session.get("findings"),
        "fixes": session.get("fixes"),
        "approvals": session.get("approvals"),
        "impact": session.get("impact"),
        "code_quality": session.get("code_quality"),
        "maintainability": session.get("maintainability"),
        "structure": session.get("structure"),
        "architecture_graph": session.get("architecture_graph"),
        "recommendations": session.get("recommendations"),
        "readme": session.get("readme"),
        "created_at": session.get("created_at"),
        "updated_at": session.get("updated_at"),
    }


@app.route("/")
def index():
    return send_from_directory(FRONTEND, "index.html")


@app.route("/assets/<path:filename>")
def serve_assets(filename):
    return send_from_directory(FRONTEND / "assets", filename)


@app.route("/<path:filename>")
def serve_public(filename):
    return send_from_directory(FRONTEND, filename)


@app.route("/sessions")
@app.route("/sessions/")
def get_sessions():
    """Only the caller's own analyses. This used to list every session on the
    host, exposing the names of repositories other people had analysed."""
    owner = _owner_id()
    sessions = []
    for path in snapshot.OUTPUTS_DIR.glob("*_live.json"):
        sid = path.name.replace("_live.json", "")
        record = snapshot.get_session(sid)
        if not record:
            continue
        if record.get("owner") and record["owner"] != owner:
            continue
        summary = snapshot.get_session_summary(sid)
        if summary:
            sessions.append(summary)
    sessions.sort(key=lambda s: s.get("created_at") or "", reverse=True)
    return jsonify(sessions)


@app.route("/health")
def health():
    return jsonify({"status": "ok", "version": "1.0.0"})


@app.route("/health/providers")
def health_providers():
    return jsonify(registry.check_health())


def _get_current_token() -> str:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        if token:
            return token
    return session.get("github_token", "")


def _fetch_github_user(token: str) -> dict | None:
    if not token:
        return None
    try:
        r = requests.get(
            "https://api.github.com/user",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "Argus/1.0",
            },
            timeout=10,
        )
        if r.status_code == 200:
            return r.json()
    except Exception as exc:
        log.warning("Failed to fetch user from GitHub API: %s", exc)
    return None


@app.route("/auth/github/login")
def github_login():
    if not GITHUB_CLIENT_ID:
        return jsonify({
            "error": "GITHUB_CLIENT_ID is not configured in .env. Please set up a GitHub OAuth App."
        }), 500

    redirect_uri = f"{request.host_url.rstrip('/')}/auth/github/callback"
    state = str(uuid.uuid4())
    session["oauth_state"] = state

    scope = "repo,read:user"
    github_auth_url = (
        f"https://github.com/login/oauth/authorize"
        f"?client_id={GITHUB_CLIENT_ID}"
        f"&redirect_uri={redirect_uri}"
        f"&scope={scope}"
        f"&state={state}"
    )
    return redirect(github_auth_url)


@app.route("/auth/github/callback")
def github_callback():
    code = request.args.get("code")
    err = request.args.get("error")

    if err:
        return redirect(f"{FRONTEND_URL}/?auth_error={err}")
    if not code:
        return redirect(f"{FRONTEND_URL}/?auth_error=missing_code")

    # Verify the anti-CSRF state we issued in /auth/github/login. Without this
    # an attacker can complete the flow and bind their account to the victim's
    # session. The state is single-use.
    expected = session.pop("oauth_state", None)
    provided = request.args.get("state", "")
    if not expected or not provided or not hmac.compare_digest(str(expected), provided):
        return redirect(f"{FRONTEND_URL}/?auth_error=state_mismatch")

    if not GITHUB_CLIENT_ID or not GITHUB_CLIENT_SECRET:
        return redirect(f"{FRONTEND_URL}/?auth_error=oauth_not_configured")

    try:
        token_resp = requests.post(
            "https://github.com/login/oauth/access_token",
            headers={"Accept": "application/json"},
            data={
                "client_id": GITHUB_CLIENT_ID,
                "client_secret": GITHUB_CLIENT_SECRET,
                "code": code,
            },
            timeout=15,
        )
        token_data = token_resp.json()
        access_token = token_data.get("access_token")

        if not access_token:
            error_desc = token_data.get("error_description", "token_exchange_failed")
            return redirect(f"{FRONTEND_URL}/?auth_error={error_desc}")

        user_info = _fetch_github_user(access_token)
        if user_info:
            session["github_token"] = access_token
            session["github_user"] = {
                "login": user_info.get("login"),
                "name": user_info.get("name") or user_info.get("login"),
                "avatar_url": user_info.get("avatar_url"),
                "html_url": user_info.get("html_url"),
                "public_repos": user_info.get("public_repos", 0),
                "total_private_repos": user_info.get("total_private_repos", 0),
            }

        # The token is deliberately NOT placed in the redirect URL: query
        # strings land in browser history, Referer headers and proxy logs.
        # It lives only in the signed session cookie set above.
        return redirect(f"{FRONTEND_URL}/?auth=success")
    except Exception:
        log.exception("OAuth exchange error")
        return redirect(f"{FRONTEND_URL}/?auth_error=exchange_failed")


@app.route("/auth/user")
def auth_user():
    token = _get_current_token()
    if not token:
        return jsonify({"authenticated": False, "user": None})

    user = session.get("github_user")
    if not user:
        user_data = _fetch_github_user(token)
        if user_data:
            user = {
                "login": user_data.get("login"),
                "name": user_data.get("name") or user_data.get("login"),
                "avatar_url": user_data.get("avatar_url"),
                "html_url": user_data.get("html_url"),
                "public_repos": user_data.get("public_repos", 0),
                "total_private_repos": user_data.get("total_private_repos", 0),
            }
            session["github_user"] = user

    if user:
        return jsonify({"authenticated": True, "user": user, "token": token})
    return jsonify({"authenticated": False, "user": None})


@app.route("/auth/repos")
def auth_repos():
    token = _get_current_token()
    if not token:
        return jsonify({"error": "Unauthorized. Please sign in with GitHub."}), 401

    try:
        page = request.args.get("page", 1, type=int)
        per_page = min(request.args.get("per_page", 100, type=int), 100)
        visibility = request.args.get("visibility", "all")

        url = f"https://api.github.com/user/repos?sort=updated&per_page={per_page}&page={page}&visibility={visibility}&affiliation=owner,collaborator"
        r = requests.get(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "Argus/1.0",
            },
            timeout=15,
        )
        if r.status_code != 200:
            return jsonify({"error": f"GitHub API error: {r.status_code}"}), r.status_code

        raw_repos = r.json()
        repos = [
            {
                "id": repo.get("id"),
                "name": repo.get("name"),
                "full_name": repo.get("full_name"),
                "private": repo.get("private", False),
                "html_url": repo.get("html_url"),
                "description": repo.get("description") or "",
                "language": repo.get("language") or "Other",
                "stars": repo.get("stargazers_count", 0),
                "forks": repo.get("forks_count", 0),
                "updated_at": repo.get("updated_at", ""),
                "default_branch": repo.get("default_branch", "main"),
            }
            for repo in raw_repos
            if isinstance(repo, dict)
        ]
        return jsonify({"repos": repos, "count": len(repos)})
    except Exception as exc:
        log.exception("Failed to fetch user repositories")
        return jsonify({"error": str(exc)}), 500


@app.route("/auth/logout", methods=["POST"])
def auth_logout():
    session.pop("github_token", None)
    session.pop("github_user", None)
    session.pop("oauth_state", None)
    return jsonify({"authenticated": False, "message": "Logged out successfully"})


@app.route("/analyze", methods=["POST"])
def analyze():
    allowed, msg = allow_request(request.remote_addr, max_requests=10, window_seconds=60)
    if not allowed:
        return jsonify({"error": msg}), 429

    body = request.get_json(force=True, silent=True) or {}
    repo_url = (body.get("repo_url") or "").strip()
    mode = body.get("execution_mode", "autonomous")
    auth_token = body.get("token") or _get_current_token()

    ok, err, normalized = validate_github_url(repo_url)
    if not ok:
        return jsonify({"error": err}), 400

    session_id = uuid.uuid4().hex[:16]
    snapshot.init_session(session_id, normalized, mode, owner=_owner_id())

    if not _submit_analysis(session_id, normalized, mode, auth_token):
        snapshot.delete_session(session_id)
        return jsonify({"error": "Argus is at capacity. Try again in a moment."}), 503

    log.info("Analysis queued session=%s repo=%s", session_id, normalized)
    return jsonify({"session_id": session_id, "status": "queued"}), 202


@app.route("/analyze/upload", methods=["POST"])
def analyze_upload():
    """Analyse an uploaded folder or .zip archive.

    Accepts either a single ``archive`` field containing a .zip, or repeated
    ``files`` fields whose ``paths`` counterpart carries each file's path
    within the chosen folder (what a browser directory picker provides).
    No GitHub access is involved, so private code never leaves the host.
    """
    allowed, msg = allow_request(request.remote_addr, max_requests=6, window_seconds=60)
    if not allowed:
        return jsonify({"error": msg}), 429

    archive = request.files.get("archive")
    loose = request.files.getlist("files")
    if not archive and not loose:
        return jsonify({"error": "Attach a .zip archive or a folder's files"}), 400

    mode = request.form.get("execution_mode", "autonomous")
    label = (request.form.get("name") or "").strip()[:120]

    slug, workspace = uploads.new_workspace()
    try:
        if archive:
            filename = (archive.filename or "").lower()
            if not filename.endswith(".zip"):
                raise UploadRejected("Only .zip archives are supported")
            stats = uploads.extract_zip(archive, workspace)
            label = label or Path(archive.filename or "archive.zip").stem
        else:
            declared = request.form.getlist("paths")
            pairs = []
            for index, storage in enumerate(loose):
                raw = declared[index] if index < len(declared) else (storage.filename or "")
                pairs.append((raw, storage))
            stats = uploads.store_files(pairs, workspace)
            if not label:
                first = next((d for d in declared if d), "")
                label = first.replace("\\", "/").split("/")[0] or "Uploaded folder"
    except UploadRejected as exc:
        uploads.discard_workspace(slug)
        return jsonify({"error": str(exc)}), 400
    except Exception:
        uploads.discard_workspace(slug)
        log.exception("Upload ingestion failed")
        return jsonify({"error": "Could not read that upload"}), 400

    session_id = uuid.uuid4().hex[:16]
    display = label or "Uploaded folder"
    snapshot.init_session(session_id, display, mode, owner=_owner_id(), source_type="upload")

    meta = {**stats, "slug": slug, "repo_path": str(workspace)}
    queued = _submit_analysis(
        session_id,
        "",
        mode,
        None,
        source_type="upload",
        repo_path=str(workspace),
        display_name=display,
        source_meta=meta,
    )
    if not queued:
        uploads.discard_workspace(slug)
        snapshot.delete_session(session_id)
        return jsonify({"error": "Argus is at capacity. Try again in a moment."}), 503

    log.info("Upload analysis queued session=%s files=%s", session_id, stats["files"])
    return jsonify({
        "session_id": session_id,
        "status": "queued",
        "name": display,
        "files": stats["files"],
        "skipped": stats["skipped"],
    }), 202


@app.route("/compare", methods=["POST"])
def compare_repos():
    # This endpoint starts two clones per call and previously had no limiter
    # at all, so it was the cheapest way to fill the host's disk.
    allowed, msg = allow_request(request.remote_addr, max_requests=4, window_seconds=60)
    if not allowed:
        return jsonify({"error": msg}), 429

    body = request.get_json(force=True, silent=True) or {}
    urls = body.get("repos", [])
    if not isinstance(urls, list) or len(urls) != 2:
        return jsonify({"error": "Provide exactly 2 repo URLs in 'repos' array"}), 400

    results = []
    for url in urls:
        ok, err, normalized = validate_github_url(url)
        if not ok:
            return jsonify({"error": f"Invalid URL '{url}': {err}"}), 400
        results.append(normalized)

    # Start two analysis sessions in parallel
    session_ids = []
    owner = _owner_id()
    for normalized in results:
        sid = uuid.uuid4().hex[:16]
        snapshot.init_session(sid, normalized, "autonomous", owner=owner)
        if not _submit_analysis(sid, normalized, "autonomous", None):
            snapshot.delete_session(sid)
            return jsonify({"error": "Argus is at capacity. Try again in a moment."}), 503
        session_ids.append(sid)

    return jsonify({
        "comparison_id": str(uuid.uuid4())[:8],
        "session_ids": session_ids,
        "repos": results,
        "status": "both_queued"
    }), 202


@app.route("/compare/result")
def compare_result():
    sid_a = request.args.get("a")
    sid_b = request.args.get("b")
    if not sid_a or not sid_b:
        return jsonify({"error": "Provide ?a=<session_id>&b=<session_id>"}), 400

    def _summary(sid):
        s = snapshot.get_session(sid)
        if not s:
            return {"error": "session not found"}
        return {
            "repo": s.get("github", {}).get("full_name", s.get("repo_url")),
            "status": s.get("status"),
            "findings_count": len(s.get("findings", [])),
            "quality_grade": s.get("code_quality", {}).get("grade"),
            "quality_score": s.get("code_quality", {}).get("score"),
            "maintainability_grade": s.get("maintainability", {}).get("grade"),
            "node_count": (s.get("graph") or {}).get("nodes") and len(s["graph"]["nodes"]),
            "recommendations": (s.get("recommendations") or [])[:3],
        }

    return jsonify({
        "a": _summary(sid_a),
        "b": _summary(sid_b),
    })


@app.route("/session/<session_id>")
def get_session_route(session_id):
    record, error = _load_owned(session_id)
    if error:
        return error
    payload = snapshot.public_view(record)
    payload["phase"] = _derive_phase(record)
    payload["active_agents"] = _active_agents(record)
    payload["log_count"] = len(record.get("logs", []))
    return jsonify(payload)


@app.route("/stream/<session_id>")
def stream(session_id):
    try:
        start_from_log = max(0, int(request.args.get("from_log", "0")))
    except ValueError:
        start_from_log = 0

    # Authorise before opening the stream: the generator body runs outside the
    # request context, so the Flask session is not readable inside it.
    if not _owns(snapshot.get_session(session_id)):
        payload = json.dumps({"type": "error", "data": {"message": "session not found"}})
        return Response(
            iter([f"data: {payload}" + SSE_BREAK]),
            mimetype="text/event-stream",
        )

    def generate():
        last_logs = start_from_log
        last_state = None
        idle = 0
        max_idle = 1200

        yield "retry: 2000\n\n"

        try:
            while idle < max_idle:
                session = snapshot.get_session(session_id)
                if not session:
                    yield f"data: {json.dumps({'type': 'error', 'data': {'message': 'session not found'}})}\n\n"
                    return

                logs = session.get("logs", [])
                if len(logs) > last_logs:
                    for entry in logs[last_logs:]:
                        yield f"data: {json.dumps({'type': 'log', 'data': entry})}\n\n"
                    last_logs = len(logs)
                    idle = 0

                # The state frame carries the whole graph, findings and
                # summary. Re-sending it twice a second regardless of change
                # cost megabytes per analysis, so only emit on a real change.
                state_frame = json.dumps({"type": "state", "data": _public_state(session)})
                if state_frame != last_state:
                    last_state = state_frame
                    idle = 0
                    yield f"data: {state_frame}\n\n"

                if session.get("status") in ("completed", "failed"):
                    yield f"data: {json.dumps({'type': 'done', 'data': {'status': session['status']}})}\n\n"
                    return

                idle += 1
                yield ": keep-alive\n\n"
                time.sleep(0.5)
        except GeneratorExit:
            pass

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@app.route("/approve", methods=["POST"])
@app.route("/approve_fix", methods=["POST"])
def approve_fix():
    body = request.get_json(force=True, silent=True) or {}
    sid = body.get("session_id")
    aid = body.get("approval_id")
    _, error = _load_owned(sid)
    if error:
        return error
    approved = bool(body.get("approved", False))
    result = resolve_approval(sid, aid, approved)
    if result.get("error"):
        return jsonify(result), 404
    return jsonify(result)


@app.route("/query", methods=["POST"])
@app.route("/chat", methods=["POST"])
def chat():
    # Every call here spends LLM credits, so it needs its own limit.
    allowed, msg = allow_request(request.remote_addr, max_requests=20, window_seconds=60)
    if not allowed:
        return jsonify({"error": msg}), 429

    body = request.get_json(force=True, silent=True) or {}
    sid = body.get("session_id")
    q = body.get("query") or body.get("message") or ""
    model = body.get("model") or None
    if not q.strip():
        return jsonify({"error": "query required"}), 400
    if sid:
        _, error = _load_owned(sid)
        if error:
            return error
    answer = answer_query(sid, q.strip(), model)
    return jsonify({"answer": answer})


@app.route("/models")
def models_route():
    """Expose OpenRouter model catalog to the frontend."""
    from backend.llm.client import list_available_models
    return jsonify(list_available_models())


@app.route("/cve/<session_id>")
def get_cve_route(session_id):
    record, error = _load_owned(session_id)
    if error:
        return jsonify([])
    return jsonify(record.get("cve_findings", []))


@app.route("/export/<session_id>")
def export_session(session_id):
    _, error = _load_owned(session_id)
    if error:
        return error
    report = snapshot.export_report(session_id)
    if not report:
        return jsonify({"error": "session not found"}), 404
    filename = f"argus_{session_id}.json"
    response = Response(
        json.dumps(snapshot.public_view(report), indent=2),
        mimetype="application/json",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )
    return response


@app.route("/report/<session_id>")
def report_session(session_id):
    _, error = _load_owned(session_id)
    if error:
        return error
    report = snapshot.export_report(session_id)
    if not report:
        return jsonify({"error": "session not found"}), 404
    return jsonify(snapshot.public_view(report))


@app.route("/session/<session_id>", methods=["DELETE"])
def delete_session_route(session_id):
    _, error = _load_owned(session_id)
    if error:
        return error
    snapshot.delete_session(session_id)
    return jsonify({"deleted": True})


def _janitor():
    """Reclaim disk periodically: stale sessions, clones and upload folders.

    Without this the clone cache and upload workspaces grow until the host runs
    out of space, which on a small instance is a matter of hours.
    """
    while True:
        try:
            sessions = snapshot.cleanup_old_sessions()
            clones = prune_clones(CLONE_CACHE_TTL_SECONDS)
            folders = uploads.prune_workspaces(WORKSPACE_TTL_SECONDS)
            if sessions or clones or folders:
                log.info(
                    "Janitor reclaimed %d session(s), %d clone(s), %d upload(s)",
                    sessions, clones, folders,
                )
        except Exception:
            log.warning("Janitor pass failed", exc_info=True)
        time.sleep(900)


threading.Thread(target=_janitor, daemon=True, name="argus-janitor").start()


if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = PORT
    log.info("Argus listening on http://%s:%s", host, port)
    app.run(host=host, port=port, threaded=True, debug=False)
