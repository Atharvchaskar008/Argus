"""Dependency graph construction and blast-radius analysis.

Nodes are repo-relative file paths. An edge `A -> B` means "A imports B",
so the set of files affected by changing B is `ancestors(B)`.

Import specifiers are resolved against an index of the repository built once,
giving O(files x imports) resolution instead of comparing every import against
every file. Specifiers that resolve to nothing are recorded as external
packages rather than silently dropped.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import PurePosixPath

import networkx as nx

JS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
JS_INDEX = tuple(f"index{ext}" for ext in JS_EXTS)
PY_LANGS = {"python"}
JS_LANGS = {"javascript", "typescript"}

SEVERITY_RISK = {"critical": 1.0, "high": 1.0, "medium": 0.6, "low": 0.3}

# Bare specifiers that are always standard library / runtime, never first-party.
_PY_STDLIB_HINT = {
    "os", "sys", "re", "json", "ast", "time", "typing", "pathlib", "logging",
    "threading", "subprocess", "collections", "datetime", "uuid", "math",
    "itertools", "functools", "dataclasses", "enum", "io", "shutil", "tempfile",
    "urllib", "hashlib", "secrets", "zipfile", "csv", "random", "abc", "copy",
    "contextlib", "traceback", "warnings", "glob", "pickle", "socket", "struct",
    "__future__", "unittest", "sqlite3", "base64", "textwrap", "inspect",
    "importlib", "operator", "string", "enum", "queue", "signal", "errno",
}


class _Index:
    """Lookup tables over the parsed file list, built once per analysis."""

    def __init__(self, files: list[dict]):
        self.by_path: dict[str, dict] = {}
        self.by_noext: dict[str, list[str]] = defaultdict(list)
        self.by_stem: dict[str, list[str]] = defaultdict(list)
        self.by_pymodule: dict[str, str] = {}
        self.by_suffix_dir: dict[str, list[str]] = defaultdict(list)

        for record in files:
            path = (record.get("path") or "").replace("\\", "/")
            if not path:
                continue
            self.by_path[path] = record
            pure = PurePosixPath(path)

            noext = path[: -len(pure.suffix)] if pure.suffix else path
            self.by_noext[noext].append(path)
            self.by_stem[pure.stem].append(path)

            if record.get("language") in PY_LANGS:
                module = noext.replace("/", ".")
                self.by_pymodule.setdefault(module, path)
                if pure.name == "__init__.py":
                    pkg = str(pure.parent).replace("/", ".")
                    if pkg not in (".", ""):
                        self.by_pymodule.setdefault(pkg, path)

            # Every directory suffix, so Go/Java package paths can match a tail.
            parent = str(pure.parent)
            if parent not in (".", ""):
                parts = parent.split("/")
                for i in range(len(parts)):
                    self.by_suffix_dir["/".join(parts[i:])].append(path)

    def file(self, candidate: str) -> str | None:
        return candidate if candidate in self.by_path else None

    def resolve_noext(self, candidate: str) -> str | None:
        """Match a path without an extension, e.g. 'src/lib/api'."""
        hits = self.by_noext.get(candidate)
        if hits:
            return sorted(hits)[0]
        return None


def _norm_relative(base_dir: str, spec: str) -> str:
    """Join an import specifier onto a directory, collapsing . and .. segments."""
    parts: list[str] = [p for p in base_dir.split("/") if p and p != "."]
    for segment in spec.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if parts:
                parts.pop()
        else:
            parts.append(segment)
    return "/".join(parts)


def _resolve_js(spec: str, source_path: str, index: _Index) -> str | None:
    base_dir = str(PurePosixPath(source_path).parent)
    base_dir = "" if base_dir == "." else base_dir

    candidates: list[str] = []
    if spec.startswith("."):
        candidates.append(_norm_relative(base_dir, spec))
    elif spec.startswith(("@/", "~/", "src/", "/")):
        trimmed = spec.lstrip("@~/")
        # Common aliases point at a source root; try a few.
        for root in ("", "src", "app", "frontend/src", "client/src"):
            candidates.append(f"{root}/{trimmed}".strip("/"))
    else:
        return None  # bare specifier -> external package

    for candidate in candidates:
        if not candidate:
            continue
        if (hit := index.file(candidate)):
            return hit
        if (hit := index.resolve_noext(candidate)):
            return hit
        for ext in JS_EXTS:
            if (hit := index.file(candidate + ext)):
                return hit
        for name in JS_INDEX:
            if (hit := index.file(f"{candidate}/{name}")):
                return hit
    return None


def _resolve_python(spec: str, source_path: str, index: _Index) -> str | None:
    if spec.startswith("."):
        level = len(spec) - len(spec.lstrip("."))
        remainder = spec[level:]
        base = PurePosixPath(source_path).parent
        for _ in range(level - 1):
            base = base.parent
        base_dir = str(base).strip("/")
        if base_dir == ".":
            base_dir = ""

        # `from .c import other` may name module .c (with symbol `other`) or
        # module .c.other, so try the longest path first and then drop
        # trailing components.
        segments = [part for part in remainder.split(".") if part]
        while True:
            candidate = _norm_relative(base_dir, "/".join(segments)) if segments else base_dir
            candidate = candidate.strip("/")
            if candidate and candidate != ".":
                for suffix in (".py", "/__init__.py", ".pyi"):
                    if (hit := index.file(candidate + suffix)):
                        return hit
                if (hit := index.resolve_noext(candidate)):
                    return hit
            if not segments:
                return None
            segments.pop()

    # Absolute dotted path. `from a.b import c` may name a module or a symbol,
    # so try the full path first, then drop trailing components.
    parts = spec.split(".")
    while parts:
        module = ".".join(parts)
        if (hit := index.by_pymodule.get(module)):
            if hit != source_path:
                return hit
        parts.pop()
    return None


def _resolve_pathlike(spec: str, index: _Index, exts: tuple[str, ...]) -> str | None:
    """Shared resolution for Go / Java / Rust style package paths."""
    as_path = spec.replace(".", "/").replace("::", "/").strip("/")
    if not as_path:
        return None

    for ext in exts:
        if (hit := index.file(as_path + ext)):
            return hit
    if (hit := index.resolve_noext(as_path)):
        return hit

    # Match the tail of the specifier against a directory in the repo.
    segments = as_path.split("/")
    for i in range(len(segments)):
        tail = "/".join(segments[i:])
        if tail in index.by_suffix_dir:
            return sorted(index.by_suffix_dir[tail])[0]
    # Last resort: a uniquely named file matching the final segment.
    hits = index.by_stem.get(segments[-1]) or []
    if len(hits) == 1:
        return hits[0]
    return None


def _external_name(spec: str, language: str) -> str | None:
    """Reduce a bare specifier to the package a human would install."""
    spec = spec.strip()
    if not spec or spec.startswith("."):
        return None
    if language in JS_LANGS:
        if spec.startswith("@"):
            parts = spec.split("/")
            return "/".join(parts[:2]) if len(parts) >= 2 else spec
        return spec.split("/")[0]
    if language in PY_LANGS:
        top = spec.split(".")[0]
        return None if top in _PY_STDLIB_HINT or not top else top
    return spec.split("/")[0]


def _resolve(spec: str, record: dict, index: _Index) -> str | None:
    language = record.get("language") or ""
    source_path = record["path"]
    if language in JS_LANGS:
        return _resolve_js(spec, source_path, index)
    if language in PY_LANGS:
        return _resolve_python(spec, source_path, index)
    if language == "go":
        return _resolve_pathlike(spec, index, (".go",))
    if language == "java":
        return _resolve_pathlike(spec.rstrip(".*"), index, (".java",))
    if language == "rust":
        return _resolve_pathlike(spec.replace("crate::", ""), index, (".rs",))
    if language == "ruby":
        return _resolve_pathlike(spec, index, (".rb",))
    return None


def _risk_for_path(path: str, findings: list | None) -> float:
    if not findings:
        return 0.0
    target = path.replace("\\", "/").lower()
    score = 0.0
    for finding in findings:
        fpath = (finding.get("file") or "").replace("\\", "/").lower()
        if fpath and (fpath == target or target.endswith(fpath) or fpath.endswith(target)):
            severity = (finding.get("severity") or "").lower()
            score = max(score, SEVERITY_RISK.get(severity, 0.4))
    return score


def build_dependency_graph(
    files: list[dict], repo_path: str = "", findings: list | None = None
) -> dict:
    """Resolve imports into a file-level dependency graph."""
    index = _Index(files)
    graph = nx.DiGraph()

    external_counts: dict[str, int] = defaultdict(int)
    stdlib_imports = 0
    unresolved = 0

    for record in files:
        path = record.get("path")
        if not path:
            continue
        risk = _risk_for_path(path, findings)
        graph.add_node(
            path,
            path=path,
            language=record.get("language", "other"),
            lines=record.get("lines", 0),
            functions=len(record.get("functions") or []),
            risk_score=risk,
            has_issue=risk > 0,
        )

    for record in files:
        source = record.get("path")
        if not source:
            continue
        language = record.get("language") or ""
        for spec in record.get("imports") or []:
            target = _resolve(spec, record, index)
            if target and target != source:
                graph.add_edge(source, target, edge_type="imports_edge", specifier=spec)
                continue
            name = _external_name(spec, language)
            if name:
                external_counts[name] += 1
            elif spec.split(".")[0] in _PY_STDLIB_HINT:
                stdlib_imports += 1
            else:
                unresolved += 1

    in_degree = dict(graph.in_degree())
    nodes = [
        {
            "id": node,
            "path": data.get("path", node),
            "language": data.get("language", "other"),
            "lines": data.get("lines", 0),
            "functions": data.get("functions", 0),
            "risk_score": data.get("risk_score", 0.0),
            "has_issue": data.get("has_issue", False),
            "dependents": in_degree.get(node, 0),
        }
        for node, data in graph.nodes(data=True)
    ]
    edges = [
        {
            "source": u,
            "target": v,
            "type": data.get("edge_type", "imports_edge"),
            "specifier": data.get("specifier", ""),
        }
        for u, v, data in graph.edges(data=True)
    ]

    externals = [
        {"name": name, "imported_by": count}
        for name, count in sorted(external_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    cycles: list[list[str]] = []
    try:
        for cycle in nx.simple_cycles(graph):
            cycles.append(cycle)
            if len(cycles) >= 10:
                break
    except Exception:  # pragma: no cover - defensive, nx version differences
        cycles = []

    return {
        "graph": graph,
        "nodes": nodes,
        "edges": edges,
        "externals": externals,
        "cycles": cycles,
        "metrics": {
            "node_count": graph.number_of_nodes(),
            "edge_count": graph.number_of_edges(),
            "external_count": len(externals),
            "stdlib_imports": stdlib_imports,
            "unresolved_imports": unresolved,
            "cycle_count": len(cycles),
        },
    }


def most_depended_on(graph: nx.DiGraph, limit: int = 10) -> list[dict]:
    """Files with the most dependents — the risky places to change."""
    ranked = sorted(graph.in_degree(), key=lambda kv: (-kv[1], kv[0]))
    return [{"path": path, "dependents": count} for path, count in ranked[:limit] if count]


def impact_analysis(graph: nx.DiGraph, target: str) -> dict:
    """Blast radius: every file that transitively imports `target`."""
    if target not in graph:
        for node in graph.nodes:
            if node == target or node.endswith(target) or target in node:
                target = node
                break

    if target not in graph:
        return {
            "target": target,
            "affected": [],
            "direct": [],
            "human_readable": [],
            "blast_radius": 0,
            "depth": 0,
        }

    try:
        affected = nx.ancestors(graph, target)
    except nx.NetworkXError:
        affected = set()

    direct = sorted(graph.predecessors(target))

    depth = 0
    if affected:
        frontier, seen = set(direct), set(direct)
        while frontier:
            depth += 1
            nxt: set[str] = set()
            for node in frontier:
                for pred in graph.predecessors(node):
                    if pred not in seen:
                        seen.add(pred)
                        nxt.add(pred)
            frontier = nxt
            if depth > 50:
                break

    ordered = sorted(affected)
    return {
        "target": target,
        "affected": ordered,
        "direct": direct,
        "human_readable": [PurePosixPath(p).name for p in ordered[:12]],
        "blast_radius": len(ordered),
        "depth": depth,
    }
