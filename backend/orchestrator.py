"""
Argus analysis orchestrator.

Coordinates real repository analysis, GitHub API, and LLM insights.
Delegates heavy lifting to stateless utils; persists state via snapshot.
"""

from __future__ import annotations

import json
import logging
import uuid
import threading

from backend.config import AGENT_IDS, MAX_REPO_FILES
from backend.core import snapshot
from backend.analyzers.code_quality import analyze_code_quality
from backend.github.api import fetch_contributors, fetch_full_github_intel
from backend.core.graph_builder import build_dependency_graph, impact_analysis
from backend.llm.client import chat as llm_chat
from backend.llm.client import generate as llm_generate
from backend.llm.fixer import generate_fix
from backend.analyzers.maintainability import analyze_folder_structure, analyze_maintainability
from backend.analyzers.parser import scan_repo
from backend.analyzers.readme_analyzer import analyze_readme
from backend.core.recommendations import build_recommendations
from backend.github.repo_cloner import clone_repo, discard_clone
from backend.github.repo_validate import check_repo_size, validate_github_url
from backend.analyzers.security_scanner import scan_repository
from backend.core.uploads import discard_workspace
from backend.agents.workflow import app as workflow_app

log = logging.getLogger("argus.orchestrator")


def run_analysis(
    session_id: str,
    repo_url: str = "",
    execution_mode: str = "autonomous",
    auth_token: str | None = None,
    *,
    source_type: str = "github",
    repo_path: str = "",
    display_name: str = "",
    source_meta: dict | None = None,
) -> None:
    """Run the full analysis pipeline for one session.

    ``source_type`` is ``"github"`` (clone ``repo_url``) or ``"upload"``
    (analyse the already-extracted tree at ``repo_path``). Ephemeral
    workspaces are removed in the ``finally`` block either way, so a failed
    run cannot leak a private clone or an uploaded folder onto disk.
    """
    source_meta = dict(source_meta or {})
    try:
        if source_type == "github":
            ok, err, normalized = validate_github_url(repo_url)
            if not ok:
                snapshot.emit_log(session_id, err, "error", "MonitorAgent")
                snapshot.finalize_session(session_id, "failed")
                return
            repo_url = normalized or repo_url
        elif not repo_path:
            snapshot.emit_log(session_id, "No uploaded source to analyse", "error", "MonitorAgent")
            snapshot.finalize_session(session_id, "failed")
            return

        # Initial Agent States setup in snapshot
        for name in AGENT_IDS:
            snapshot.emit_agent(session_id, name, "IDLE", "Standing by")
        snapshot.emit_log(session_id, "Mission control online - analysis queued", agent="MonitorAgent")
        snapshot.emit_agent(session_id, "MonitorAgent", "RUNNING", "Orchestrating pipeline")
        snapshot.set_lifecycle(session_id, "analyzing", 8)

        # Initial AgentState for LangGraph
        initial_state = {
            "session_id": session_id,
            "repo_url": repo_url,
            "source_type": source_type,
            "display_name": display_name or repo_url,
            "source_meta": source_meta,
            "execution_mode": execution_mode,
            "repo_path": repo_path,
            "externals": [],
            "cycles": [],
            "graph_metrics": {},
            "languages": {},
            "files": [],
            "findings": [],
            "cve_findings": [],
            "cve_report": {},
            "impact": {},
            "summary": {},
            "readme": {},
            "code_quality": {},
            "maintainability": {},
            "structure": {},
            "fixes": [],
            "approvals": [],
            "agent_states": {},
            "progress": 8,
            "status": "analyzing",
            "graph_nodes": [],
            "graph_edges": [],
            "github": {},
            "contributors": [],
            "auth_token": auth_token or "",
            "error": "",
        }

        config = {"configurable": {"thread_id": session_id}}
        
        # Invoke LangGraph workflow
        final_state = workflow_app.invoke(initial_state, config)
        
        # If in autonomous mode (or no pending approvals), resume to finalize
        if execution_mode != "approval" or not any(a.get("status") == "pending" for a in final_state.get("approvals", [])):
            final_state = workflow_app.invoke(None, config)

        if final_state.get("status") == "failed":
            snapshot.finalize_session(session_id, "failed")

    except Exception as exc:
        import traceback
        log.exception("Orchestration failed for session %s", session_id)
        snapshot.emit_log(session_id, f"Analysis failed: {exc}", "error", "MonitorAgent")
        snapshot.emit_log(session_id, traceback.format_exc()[-500:], "error", "MonitorAgent")
        snapshot.finalize_session(session_id, "failed")
    finally:
        _release_workspace(session_id, source_type, source_meta)


def _release_workspace(session_id: str, source_type: str, source_meta: dict) -> None:
    """Delete an uploaded folder or a private clone once analysis is done."""
    try:
        if source_type == "upload":
            slug = source_meta.get("slug")
            if slug and discard_workspace(slug):
                log.info("Removed upload workspace for session %s", session_id)
            return

        state = snapshot.get_session(session_id) or {}
        meta = state.get("source_meta") or source_meta
        if meta.get("ephemeral"):
            path = state.get("repo_path") or source_meta.get("repo_path") or ""
            if path and discard_clone(path):
                log.info("Removed private clone for session %s", session_id)
    except Exception:  # pragma: no cover - cleanup must never mask the result
        log.warning("Workspace cleanup failed for session %s", session_id, exc_info=True)


def answer_query(session_id: str, query: str, model: str | None = None) -> str:
    session = snapshot.get_session(session_id)
    if not session:
        return "No active analysis session."
    
    ctx = json.dumps(
        {
            "repo": session.get("github", {}).get("full_name") or session.get("repo_url"),
            "summary": session.get("summary", {}),
            "structure": session.get("structure", {}),
            "architecture": session.get("architecture_graph", {}).get("markdown_summary"),
            "c4_overview": session.get("architecture_graph", {}).get("c4_models"),
            "code_quality": session.get("code_quality", {}),
            "maintainability": session.get("maintainability", {}),
            "findings": session.get("findings", []),
            "cve_findings": session.get("cve_findings", []),
            "impact": session.get("impact", {}),
            "recommendations": session.get("recommendations", []),
        },
        indent=2,
    )
    text, _ = llm_chat(ctx, query, model=model)
    return text



def resolve_approval(session_id: str, approval_id: str, approved: bool) -> dict:
    config = {"configurable": {"thread_id": session_id}}
    state = workflow_app.get_state(config)
    if state and state.values:
        approvals = list(state.values.get("approvals", []))
        found_approval = None
        for approval in approvals:
            if approval.get("id") == approval_id:
                approval["approved"] = approved
                approval["status"] = "approved" if approved else "rejected"
                found_approval = approval
                break
        
        if found_approval:
            # Update state in LangGraph
            workflow_app.update_state(config, {"approvals": approvals}, as_node="fix_agent")
            
            # Log approval updates to snapshot JSON file immediately for the frontend
            snapshot.merge_session(session_id, {"approvals": approvals})
            snapshot.emit_log(
                session_id,
                f"Supervisor {'approved' if approved else 'rejected'} fix for {found_approval.get('file')}",
                "approval" if approved else "warn",
                "FixAgent",
            )
            snapshot.emit_agent(session_id, "FixAgent", "COMPLETED", "Patch approved" if approved else "Rejected")
            
            # Resume LangGraph thread to run the finalize_node in background
            threading.Thread(
                target=workflow_app.invoke,
                args=(None, config),
                daemon=True
            ).start()
            
            return {"success": True, "approval": found_approval}
            
    # Fallback in case LangGraph session state isn't found/initialized
    session = snapshot.get_session(session_id)
    if not session:
        return {"error": "session not found"}
    for approval in session.get("approvals", []):
        if approval.get("id") == approval_id:
            approval["approved"] = approved
            approval["status"] = "approved" if approved else "rejected"
            snapshot.merge_session(session_id, {"approvals": session["approvals"]})
            snapshot.emit_log(
                session_id,
                f"Supervisor {'approved' if approved else 'rejected'} fix for {approval.get('file')}",
                "approval" if approved else "warn",
                "FixAgent",
            )
            snapshot.emit_agent(session_id, "FixAgent", "COMPLETED", "Patch approved" if approved else "Rejected")
            return {"success": True, "approval": approval}
    return {"error": "approval not found"}

