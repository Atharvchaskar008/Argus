"""
LangGraph agent workflow engine for Argus.

Replaces simulated Jac OSP runtime with stateful StateGraph orchestration.
"""

from __future__ import annotations

import uuid
import logging
from typing import TypedDict, Dict, List, Any

from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.memory import MemorySaver

from backend.config import AGENT_IDS, MAX_REPO_FILES
from backend.core import snapshot
from backend.analyzers.code_quality import analyze_code_quality
from backend.github.api import fetch_contributors, fetch_full_github_intel
from backend.core.graph_builder import build_dependency_graph, impact_analysis, most_depended_on
from backend.llm.fixer import generate_fix
from backend.analyzers.maintainability import analyze_folder_structure, analyze_maintainability
from backend.analyzers.parser import language_breakdown, scan_repo
from backend.analyzers.readme_analyzer import analyze_readme
from backend.analyzers.architecture import generate_architecture_analysis
from backend.core.recommendations import build_recommendations
from backend.github.repo_cloner import clone_repo
from backend.github.repo_validate import check_repo_size, validate_github_url
from backend.analyzers.security_scanner import scan_repository
from backend.analyzers.dependencies import scan_dependencies
from backend.analyzers.summarizer import _detect_stack, heuristic_summary
from backend.llm.client import generate as llm_generate

log = logging.getLogger("argus.workflow")


class AgentState(TypedDict):
    session_id: str
    repo_url: str
    source_type: str          # "github" | "upload"
    display_name: str
    source_meta: Dict[str, Any]
    execution_mode: str
    repo_path: str
    files: List[Dict[str, Any]]
    findings: List[Dict[str, Any]]
    cve_findings: List[Dict[str, Any]]
    cve_report: Dict[str, Any]
    impact: Dict[str, Any]
    summary: Dict[str, Any]
    readme: Dict[str, Any]
    code_quality: Dict[str, Any]
    maintainability: Dict[str, Any]
    structure: Dict[str, Any]
    architecture_graph: Dict[str, Any]
    fixes: List[Dict[str, Any]]
    approvals: List[Dict[str, Any]]
    agent_states: Dict[str, Dict[str, str]]
    progress: int
    status: str
    graph_nodes: List[Dict[str, Any]]
    graph_edges: List[Dict[str, Any]]
    externals: List[Dict[str, Any]]
    cycles: List[List[str]]
    graph_metrics: Dict[str, Any]
    languages: Dict[str, int]
    github: Dict[str, Any]
    contributors: List[Dict[str, Any]]
    auth_token: str
    error: str


# Helper functions to log and update snapshot
def _log(state: AgentState, msg: str, level: str = "info", agent: str = "") -> None:
    snapshot.emit_log(state["session_id"], msg, level, agent)


def _agent(state: AgentState, name: str, state_val: str, action: str = "") -> None:
    snapshot.emit_agent(state["session_id"], name, state_val, action)
    state["agent_states"][name] = {"name": name, "state": state_val, "last_action": action}


def _push_snapshot(state: AgentState, extra: Dict[str, Any] | None = None) -> None:
    agents = {
        name: {
            "name": name,
            "state": state["agent_states"].get(name, {}).get("state", "IDLE"),
            "last_action": state["agent_states"].get(name, {}).get("last_action", ""),
        }
        for name in AGENT_IDS
    }
    
    patch: Dict[str, Any] = {
        "agents": agents,
        "graph": {
            "nodes": state["graph_nodes"],
            "edges": state["graph_edges"],
        },
        "progress": state["progress"],
        "status": state["status"],
    }
    if extra:
        patch.update(extra)
    snapshot.merge_session(state["session_id"], patch)


def _ensure_summary_shape(
    summary: dict,
    recommendations: list,
    findings: list,
    maintainability: dict,
    code_quality: dict,
    metrics: dict,
) -> dict:
    safe = dict(summary or {})
    technologies = safe.get("technologies") or ["Unknown"]
    architecture = safe.get("architecture") or "Architecture overview unavailable."
    purpose = safe.get("purpose") or "Repository analysis completed with fallback data."
    complexity = safe.get("complexity") or "Unknown"

    def complexity_score(level: str, count: int) -> int:
        base = {"Low": 35, "Medium": 65, "High": 85}.get(level, 50)
        return min(100, max(10, base + min(count // 10, 10)))

    def security_insights(f_list: list) -> list[str]:
        if not f_list:
            return ["No critical patterns detected by heuristic scan."]
        insights = []
        for finding in f_list[:3]:
            insights.append(
                f"{finding.get('severity', 'info').title()}: {finding.get('title', 'Issue found')} "
                f"at {finding.get('file', 'unknown file')}:{finding.get('line', '?')}"
            )
        return insights

    safe.setdefault("repo_type", "General Software Project")
    safe["technologies"] = technologies
    safe["purpose"] = purpose
    safe["architecture"] = architecture
    safe["complexity"] = complexity
    safe["complexity_score"] = complexity_score(complexity, metrics.get("node_count", 0))
    safe["repository_summary"] = purpose
    safe["tech_stack"] = technologies
    safe["architecture_overview"] = architecture
    safe["security_insights"] = security_insights(findings)
    safe["maintainability_analysis"] = (maintainability.get("insights") or []) or [
        "Maintainability insights unavailable."
    ]
    safe["quality_score"] = code_quality.get("score", 0)
    safe["recommendations_preview"] = recommendations[:3]
    safe.setdefault("risk_level", "Low")
    safe.setdefault("risk_summary", "No critical patterns detected by heuristic scan.")
    safe.setdefault("source", "heuristic")
    return safe


# Node Implementations

def dependency_agent_node(state: AgentState) -> AgentState:
    """Acquire the source tree, parse it and build the dependency graph.

    Two sources are supported. A GitHub URL is enriched with API metadata and
    then cloned; an uploaded folder is already on disk, so the GitHub steps are
    skipped entirely and no network call is made.
    """
    session_id = state["session_id"]
    source_type = state.get("source_type") or "github"

    _agent(state, "MonitorAgent", "RUNNING", "Orchestrating pipeline")
    _agent(state, "DependencyAgent", "RUNNING", "Acquiring source")

    github: Dict[str, Any] = {}
    contributors: List[Dict[str, Any]] = []

    if source_type == "upload":
        repo_path = state.get("repo_path") or ""
        if not repo_path:
            _log(state, "Upload workspace is missing", "error", "DependencyAgent")
            state["status"] = "failed"
            state["error"] = "Upload workspace is missing"
            return state
        meta = state.get("source_meta") or {}
        github = {
            "full_name": state.get("display_name") or "Uploaded folder",
            "description": "Local folder uploaded for analysis",
            "source": "upload",
            "file_count": meta.get("files"),
            "bytes": meta.get("bytes"),
        }
        state["github"] = github
        _log(
            state,
            f"Analysing uploaded folder: {meta.get('files', '?')} files "
            f"({round((meta.get('bytes') or 0) / 1024)} KB)",
            agent="DependencyAgent",
        )
    else:
        repo_url = state["repo_url"]
        token = state.get("auth_token")
        _log(state, "Fetching repository metadata from GitHub API", agent="DependencyAgent")

        github = fetch_full_github_intel(repo_url, token=token)
        state["github"] = github
        contributors = fetch_contributors(repo_url, token=token) or []
        state["contributors"] = contributors
        if contributors:
            top = contributors[0]
            _log(state, f"Top contributor: {top['login']} ({top['contributions']} commits)",
                 agent="DependencyAgent")
        if github.get("error"):
            _log(state, f"GitHub API warning: {github['error']}", "warn", "DependencyAgent")
        else:
            _log(state, f"Repository {github.get('full_name')} - "
                        f"{github.get('stars', 0)} stars, {github.get('forks', 0)} forks",
                 agent="DependencyAgent")

        snapshot.set_lifecycle(session_id, "cloning", 18)
        state["progress"] = 18
        _log(state, "Cloning repository...", agent="DependencyAgent")
        clone = clone_repo(repo_url, token=token)
        if not clone["success"]:
            _agent(state, "DependencyAgent", "FAILED", "Clone failed")
            _log(state, f"Clone failed: {clone.get('error', 'unknown')}", "error", "DependencyAgent")
            state["status"] = "failed"
            state["error"] = f"Clone failed: {clone.get('error', 'unknown')}"
            _push_snapshot(state, {"github": github, "contributors": contributors})
            return state
        repo_path = clone["path"]
        state["repo_path"] = repo_path
        state["source_meta"] = {**(state.get("source_meta") or {}), "ephemeral": clone.get("ephemeral", False)}
        _log(state, f"Repository ready{' (cache hit)' if clone.get('cached') else ''}",
             agent="DependencyAgent")

    size_ok, size_msg = check_repo_size(repo_path, MAX_REPO_FILES)
    if not size_ok:
        _log(state, size_msg, "error", "DependencyAgent")
        state["status"] = "failed"
        state["error"] = size_msg
        _push_snapshot(state, {"github": github, "contributors": contributors})
        return state

    snapshot.set_lifecycle(session_id, "analyzing", 30)
    state["progress"] = 30
    structure = analyze_folder_structure(repo_path)
    state["structure"] = structure
    _log(state, f"Layout: {structure.get('layout_pattern')} - "
                f"{len(structure.get('top_level_directories', []))} top-level dirs",
         agent="DependencyAgent")

    _agent(state, "DependencyAgent", "THINKING", "Parsing source files")
    files = scan_repo(repo_path, max_files=MAX_REPO_FILES)
    state["files"] = files

    languages = language_breakdown(files)
    state["languages"] = languages
    if not files:
        _log(state, "No files in a supported language were found", "warn", "DependencyAgent")
    else:
        spread = ", ".join(f"{lang} {count}" for lang, count in list(languages.items())[:4])
        _log(state, f"Parsed {len(files)} source files ({spread})", agent="DependencyAgent")

    graph_data = build_dependency_graph(files, repo_path)
    metrics = graph_data["metrics"]

    nodes: List[Dict[str, Any]] = [{
        "id": "repo_node",
        "kind": "RepoNode",
        "repo_url": state.get("repo_url") or "",
        "repo_name": github.get("full_name") or state.get("display_name") or "Project",
        "status": "analyzing",
        "risk_level": "unknown",
        "summary": "",
    }]
    for node in graph_data["nodes"]:
        nodes.append({**node, "kind": "FileNode"})

    edges: List[Dict[str, Any]] = [
        {**edge, "kind": edge.get("type", "imports_edge"), "agent": "DependencyAgent"}
        for edge in graph_data["edges"]
    ]

    state["graph_nodes"] = nodes
    state["graph_edges"] = edges
    state["externals"] = graph_data["externals"]
    state["cycles"] = graph_data["cycles"]
    state["graph_metrics"] = metrics
    state["progress"] = 45

    _log(state, f"Dependency graph: {metrics['node_count']} files, "
                f"{metrics['edge_count']} internal imports, "
                f"{metrics['external_count']} external packages", agent="DependencyAgent")
    if metrics.get("cycle_count"):
        _log(state, f"Found {metrics['cycle_count']} import cycle(s)", "warn", "DependencyAgent")

    _agent(state, "DependencyAgent", "COMPLETED", "Dependency graph ready")
    _push_snapshot(state, {
        "github": github,
        "contributors": contributors,
        "structure": structure,
        "externals": state["externals"],
        "cycles": state["cycles"],
        "graph_metrics": metrics,
        "languages": languages,
    })
    return state


def security_agent_node(state: AgentState) -> AgentState:
    if state.get("status") == "failed":
        return state

    session_id = state["session_id"]
    repo_path = state["repo_path"]

    _agent(state, "SecurityAgent", "RUNNING", "Security scan")
    _log(state, "Running security pattern analysis...", agent="SecurityAgent")

    # Run Static Scanner Heuristics
    findings = scan_repository(repo_path)
    state["findings"] = findings
    for finding in findings[:5]:
        _log(
            state,
            f"{finding['title']} in {finding['file']}:{finding['line']}",
            "warn" if finding.get("severity") in ("high", "medium") else "info",
            "SecurityAgent",
        )

    # Dependency CVEs via OSV.dev
    _log(state, "Correlating dependencies against OSV.dev...", agent="SecurityAgent")
    cve_report = scan_dependencies(repo_path)
    cve_findings = cve_report["findings"]
    state["cve_findings"] = cve_findings
    state["cve_report"] = {k: v for k, v in cve_report.items() if k != "findings"}

    if not cve_report["scanned"]:
        _log(state, "No dependency manifests found to scan", agent="SecurityAgent")
    elif cve_findings:
        worst = cve_findings[0]
        _log(
            state,
            f"{len(cve_findings)} of {cve_report['scanned']} dependencies have advisories; "
            f"worst is {worst['name']} {worst['version']} ({worst['severity']})",
            "warn",
            "SecurityAgent",
        )
    else:
        _log(state, f"No known advisories across {cve_report['scanned']} dependencies",
             agent="SecurityAgent")

    if not cve_report["complete"]:
        _log(state, "OSV was unreachable for part of this scan, so the dependency "
                    "result is incomplete rather than clean", "warn", "SecurityAgent")
    if cve_report.get("unpinned"):
        _log(state, f"{cve_report['unpinned']} dependencies are unpinned, so their "
                    f"advisories cannot be matched to an exact version",
             agent="SecurityAgent")

    # Annotate risk onto the file nodes. The graph is built before the scan
    # runs, so without this every node keeps risk_score 0 and the UI cannot
    # colour anything.
    severity_risk = {"critical": 1.0, "high": 1.0, "medium": 0.6, "low": 0.3}
    risk_by_file: Dict[str, float] = {}
    for finding in findings:
        path = finding.get("file") or ""
        if path:
            score = severity_risk.get((finding.get("severity") or "").lower(), 0.4)
            risk_by_file[path] = max(risk_by_file.get(path, 0.0), score)

    nodes = []
    for node in state["graph_nodes"]:
        risk = risk_by_file.get(node.get("id"))
        if risk is not None:
            node = {**node, "risk_score": risk, "has_issue": True}
        nodes.append(node)
    edges = list(state["graph_edges"])

    for idx, finding in enumerate(findings):
        vuln_id = f"vuln_{idx}"
        nodes.append({
            "id": vuln_id,
            "kind": "VulnerabilityNode",
            "rule": finding.get("rule", ""),
            "severity": finding.get("severity", "medium"),
            "file": finding.get("file", ""),
            "line": finding.get("line", 0),
            "title": finding.get("title", ""),
        })
        # Link vulnerability to corresponding file
        edges.append({
            "kind": "detected_in",
            "source": vuln_id,
            "target": finding.get("file", "repo_node"),
            "reason": "security_vulnerability",
        })

    state["graph_nodes"] = nodes
    state["graph_edges"] = edges
    state["progress"] = 55
    
    _agent(state, "SecurityAgent", "COMPLETED", f"{len(findings)} findings")
    _push_snapshot(state, {
        "findings": findings,
        "cve_findings": cve_findings,
        "cve_report": state["cve_report"],
    })

    return state


def impact_agent_node(state: AgentState) -> AgentState:
    if state.get("status") == "failed":
        return state

    _agent(state, "ImpactAgent", "RUNNING", "Impact analysis")
    _log(state, "[ImpactAgent] analyzing downstream dependency impact", agent="ImpactAgent")

    # Reconstruct NetworkX graph for analysis
    import networkx as nx
    nx_graph = nx.DiGraph()
    # Only real files take part in impact analysis; RepoNode, VulnerabilityNode
    # and ApprovalNode are presentation nodes and would distort the blast radius.
    file_ids = {n["id"] for n in state["graph_nodes"] if n.get("kind") == "FileNode"}
    for node_id in file_ids:
        nx_graph.add_node(node_id)
    for edge in state["graph_edges"]:
        if edge.get("kind") == "imports_edge" and edge["source"] in file_ids and edge["target"] in file_ids:
            nx_graph.add_edge(edge["source"], edge["target"])

    # The interesting target is the file most other files depend on: changing it
    # carries the most risk. Previously this looked for any path containing
    # "auth", which was arbitrary and usually matched nothing.
    ranked = most_depended_on(nx_graph, limit=5)
    hotspots = [r for r in ranked if r["path"] != "repo_node"]
    target = hotspots[0]["path"] if hotspots else ""

    if not target and nx_graph.nodes:
        target = max(dict(nx_graph.degree()), key=dict(nx_graph.degree()).get)

    impact = impact_analysis(nx_graph, target) if target else {}
    if impact:
        impact["hotspots"] = hotspots
    state["impact"] = impact

    if impact.get("blast_radius"):
        _log(
            state,
            f"Changing {target} would affect {impact['blast_radius']} file(s), "
            f"{len(impact.get('direct', []))} directly",
            agent="ImpactAgent",
        )
    elif target:
        _log(state, f"No files depend on {target}; blast radius is zero",
             agent="ImpactAgent")
    else:
        _log(state, "Dependency graph is empty; skipping impact analysis",
             "warn", "ImpactAgent")

    state["progress"] = 68
    _agent(state, "ImpactAgent", "COMPLETED", "Impact map ready")
    _push_snapshot(state, {"impact": impact})

    return state


def explanation_agent_node(state: AgentState) -> AgentState:
    if state.get("status") == "failed":
        return state

    session_id = state["session_id"]
    repo_path = state["repo_path"]
    files = state["files"]
    findings = state["findings"]
    github = state["github"]

    _agent(state, "ExplanationAgent", "RUNNING", "Generating AI insights")
    _log(state, "[ExplanationAgent] generating architecture intelligence", agent="ExplanationAgent")

    # Heuristic metrics/quality scanning
    readme = analyze_readme(repo_path)
    code_quality = analyze_code_quality(files, repo_path)
    maintainability = analyze_maintainability(github, files, findings)

    # Compute metric counters
    node_count = len(state["graph_nodes"])
    edge_count = len(state["graph_edges"])
    metrics = {"node_count": node_count, "edge_count": edge_count}

    stack = _detect_stack(repo_path, files)
    summary = heuristic_summary(
        github.get("full_name", repo_path.split("/")[-1]),
        stack,
        findings,
        metrics,
    )

    # Richer LLM summaries if key available
    ctx = {
        "github": {
            "full_name": github.get("full_name"),
            "stars": github.get("stars"),
            "description": github.get("description"),
        },
        "modules": len(files),
        "findings_count": len(findings),
        "graph_metrics": metrics,
        "readme_found": readme.get("found"),
        "code_quality_grade": code_quality.get("grade"),
        "maintainability_grade": maintainability.get("grade"),
    }
    
    import json
    ctx_str = json.dumps(ctx, indent=0)[:8000]

    prompt_summary = (
        f"Write a 3-4 sentence repository intelligence summary for judges.\n"
        f"Repo: {github.get('full_name')}\nDescription: {github.get('description')}\n"
        f"Languages: {', '.join(github.get('languages', []))}\n"
        f"Type hint: {stack['repo_type']}\nSecurity findings: {len(findings)}\n"
        f"Modules: {len(files)}"
    )
    
    ai_summary, provider = llm_generate(prompt_summary)
    if ai_summary and provider != "heuristic":
        summary["purpose"] = ai_summary
        summary["source"] = provider
        _log(state, f"AI repository summary generated ({provider})", agent="ExplanationAgent")

    arch_prompt = (
        f"Explain the architecture of this repository in 2-3 sentences.\n"
        f"Layout: {state['structure'].get('layout_pattern')}\n"
        f"Top dirs: {', '.join(state['structure'].get('top_level_directories', [])[:8])}\n"
        f"Stack: {stack['repo_type']}"
    )
    arch_text, _ = llm_generate(arch_prompt)
    if arch_text and _ != "heuristic":
        summary["architecture"] = arch_text.strip()[:500]

    rec_prompt = f"List 5 actionable engineering recommendations as bullet points.\n{ctx_str}"
    rec_text, _ = llm_generate(rec_prompt)
    recommendations = []
    if rec_text and _ != "heuristic":
        for line in rec_text.split("\n"):
            line = line.strip().lstrip("•-*0123456789. ")
            if len(line) > 12:
                recommendations.append(line)
                
    if not recommendations:
        # Fallback recommendations
        if findings:
            recommendations.append("Address high-severity security patterns before next release.")
        recommendations.extend((maintainability.get("insights") or [])[:3])
        if not readme.get("has_install_docs"):
            recommendations.append("Add installation documentation to README.")
        if not recommendations:
            recommendations.append("Maintain modular architecture and schedule dependency audits.")

    recommendations = build_recommendations(
        summary,
        findings,
        code_quality,
        readme,
        github,
    ) or recommendations

    summary = _ensure_summary_shape(
        summary,
        recommendations,
        findings,
        maintainability,
        code_quality,
        metrics,
    )

    state["summary"] = summary
    state["readme"] = readme
    state["code_quality"] = code_quality
    state["maintainability"] = maintainability
    state["progress"] = 82

    _agent(state, "ExplanationAgent", "COMPLETED", "Intelligence report ready")
    _push_snapshot(state, {
        "summary": summary,
        "readme": readme,
        "code_quality": code_quality,
        "maintainability": maintainability,
        "recommendations": recommendations[:8],
    })

    return state


def architecture_agent_node(state: AgentState) -> AgentState:
    if state.get("status") == "failed":
        return state
        
    _agent(state, "ArchitectureAgent", "RUNNING", "Generating C4 models and flow diagrams")
    
    architecture_data = generate_architecture_analysis(state["repo_path"], state["files"])
    
    state["architecture_graph"] = architecture_data
    state["progress"] = 90
    
    _agent(state, "ArchitectureAgent", "COMPLETED", "Architecture analysis complete")
    _push_snapshot(state, {
        "architecture_graph": architecture_data
    })
    
    return state


def fix_agent_node(state: AgentState) -> AgentState:
    if state.get("status") == "failed":
        return state

    _agent(state, "FixAgent", "RUNNING", "Generating patches")

    findings = state["findings"]
    fixes = []
    approvals = []

    # Filter to high/medium findings
    target_findings = [f for f in findings if f.get("severity") in ("high", "medium")][:3]
    
    if not target_findings:
        state["progress"] = 95
        _agent(state, "FixAgent", "COMPLETED", "No fixes required")
        _push_snapshot(state, {"fixes": [], "approvals": []})
        return state

    for finding in target_findings:
        fix = generate_fix(finding)
        fixes.append({**fix, "title": finding.get("title", "Fix")})
        
        # Unique approval id
        approval_id = uuid.uuid4().hex[:8]
        approval = {
            "id": approval_id,
            "agent": "SecurityAgent",
            "question": finding["title"],
            "file": finding["file"],
            "line": finding["line"],
            "recommendation": finding["recommendation"],
            "fix_preview": fix.get("diff", ""),
            "approved": None,
            "status": "pending",
        }
        
        if state["execution_mode"] == "approval":
            approvals.append(approval)
            _log(state, f"Approval required: {finding['title']}", "approval", "FixAgent")
        else:
            approval["approved"] = True
            approval["status"] = "auto_approved"
            _log(state, f"Auto-approved patch for {finding['file']}", agent="FixAgent")

    state["fixes"] = fixes
    state["approvals"] = approvals
    state["progress"] = 95

    # If approval mode has pending approvals, set FixAgent to WAITING
    if state["execution_mode"] == "approval" and any(a["status"] == "pending" for a in approvals):
        _agent(state, "FixAgent", "WAITING", "Awaiting supervisor approval")
    else:
        _agent(state, "FixAgent", "COMPLETED", f"{len(fixes)} patches generated")

    # Map approvals to graph nodes
    nodes = list(state["graph_nodes"])
    edges = list(state["graph_edges"])

    for approval in approvals:
        nodes.append({
            "id": approval["id"],
            "kind": "ApprovalNode",
            "question": approval["question"],
            "approved": approval["approved"],
            "status": approval["status"],
            "file": approval["file"],
            "line": approval["line"],
            "recommendation": approval["recommendation"],
            "fix_preview": approval["fix_preview"],
        })
        edges.append({
            "kind": "approval_request",
            "source": "repo_node", # Linked to repo
            "target": approval["id"],
            "severity": "medium",
        })

    state["graph_nodes"] = nodes
    state["graph_edges"] = edges

    _push_snapshot(state, {
        "fixes": fixes,
        "approvals": approvals,
    })

    return state


def finalize_node(state: AgentState) -> AgentState:
    # Finalize node executes only when workflow finishes (e.g. no pending approvals or when resumed)
    # Check if there are still pending approvals. If so, don't finalize yet (remain in WAITING state)
    if state["execution_mode"] == "approval" and any(a["status"] == "pending" for a in state["approvals"]):
        return state

    state["status"] = "completed"
    state["progress"] = 100
    _agent(state, "MonitorAgent", "COMPLETED", "Mission complete")
    _agent(state, "FixAgent", "COMPLETED", f"Remediations applied/reviewed")
    _log(state, "Analysis complete - dashboard fully populated", agent="MonitorAgent")
    snapshot.finalize_session(state["session_id"], "completed")
    _push_snapshot(state, {"status": "completed"})

    return state


# Compile Workflow

workflow = StateGraph(AgentState)

# Register Nodes
workflow.add_node("dependency_agent", dependency_agent_node)
workflow.add_node("security_agent", security_agent_node)
workflow.add_node("impact_agent", impact_agent_node)
workflow.add_node("explanation_agent", explanation_agent_node)
workflow.add_node("architecture_agent", architecture_agent_node)
workflow.add_node("fix_agent", fix_agent_node)
workflow.add_node("finalize", finalize_node)

# Define Edges
workflow.add_edge(START, "dependency_agent")
workflow.add_edge("dependency_agent", "security_agent")
workflow.add_edge("security_agent", "impact_agent")
workflow.add_edge("impact_agent", "explanation_agent")
workflow.add_edge("explanation_agent", "architecture_agent")
workflow.add_edge("architecture_agent", "fix_agent")
workflow.add_edge("fix_agent", "finalize")
workflow.add_edge("finalize", END)

# We use a memory checkpoint saver to support human interrupts
# Interrupt execution AFTER the fix_agent runs (before finalize) so approvals can be processed
memory = MemorySaver()
app = workflow.compile(
    checkpointer=memory,
    interrupt_after=["fix_agent"]
)

