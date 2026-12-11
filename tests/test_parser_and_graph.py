"""Tests for multi-language parsing and dependency-graph construction.

The previous parser returned a bare stub for anything that was not Python, so
JavaScript, TypeScript, Go and Java projects produced an empty graph. These
tests pin down the behaviour that replaced it.
"""

import networkx as nx
import pytest

from backend.analyzers.parser import (
    LANGUAGES,
    language_breakdown,
    parse_source_file,
    scan_repo,
)
from backend.core.graph_builder import (
    build_dependency_graph,
    impact_analysis,
    most_depended_on,
)


def write(root, relative, content):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


# --- Python ------------------------------------------------------------------

def test_python_imports_classes_and_relative_levels(tmp_path):
    path = write(tmp_path, "pkg/mod.py", (
        "import os\n"
        "import os.path as osp\n"
        "from collections import OrderedDict\n"
        "from . import sibling\n"
        "from ..parent import thing\n"
        "\n"
        "class Widget:\n"
        "    def method(self): pass\n"
        "\n"
        "def top(): pass\n"
        "\n"
        "async def async_top(): pass\n"
    ))
    record = parse_source_file(path, "python")

    assert "os" in record["imports"]
    assert "collections.OrderedDict" in record["imports"]
    assert ".sibling" in record["imports"]
    assert "..parent.thing" in record["imports"]
    assert set(record["functions"]) >= {"Widget", "method", "top", "async_top"}
    assert record["language"] == "python"
    assert record["lines"] == 12


def test_unparseable_python_still_returns_a_record(tmp_path):
    path = write(tmp_path, "broken.py", "def (((:\n")
    record = parse_source_file(path, "python")
    assert record["imports"] == []
    assert record["functions"] == []
    assert record["path"].endswith("broken.py")


# --- JavaScript / TypeScript -------------------------------------------------

def test_js_import_forms(tmp_path):
    path = write(tmp_path, "app.jsx", (
        "import React from 'react';\n"
        "import { useState, useEffect } from 'react';\n"
        "import Layout from './components/Layout';\n"
        "import '../styles/global.css';\n"
        "export { helper } from './utils/helper';\n"
        "const lazy = await import('./pages/Settings');\n"
        "const fs = require('node:fs');\n"
        "// import Commented from './nope';\n"
        "/* import Blocked from './also-nope'; */\n"
        "export default function App() {}\n"
        "export const Button = () => null;\n"
        "class Thing {}\n"
    ))
    record = parse_source_file(path, "javascript")

    assert "react" in record["imports"]
    assert "./components/Layout" in record["imports"]
    assert "../styles/global.css" in record["imports"]
    assert "./utils/helper" in record["imports"]
    assert "./pages/Settings" in record["imports"]
    assert "node:fs" in record["imports"]
    # Comments must not contribute imports.
    assert "./nope" not in record["imports"]
    assert "./also-nope" not in record["imports"]
    assert set(record["functions"]) >= {"App", "Button", "Thing"}


def test_typescript_is_parsed_like_javascript(tmp_path):
    path = write(tmp_path, "svc.ts", "import type { A } from './types';\nexport function go() {}\n")
    record = parse_source_file(path, "typescript")
    assert "./types" in record["imports"]
    assert "go" in record["functions"]


# --- other languages ---------------------------------------------------------

def test_go_import_block_and_single(tmp_path):
    path = write(tmp_path, "main.go", (
        "package main\n\n"
        'import (\n'
        '    "fmt"\n'
        '    "github.com/gin-gonic/gin"\n'
        ')\n\n'
        'import "os"\n\n'
        "func main() {}\n"
        "func (s *Server) Handle() {}\n"
    ))
    record = parse_source_file(path, "go")
    assert {"fmt", "github.com/gin-gonic/gin", "os"} <= set(record["imports"])
    assert {"main", "Handle"} <= set(record["functions"])


def test_java_imports(tmp_path):
    path = write(tmp_path, "App.java", (
        "package com.example;\n"
        "import java.util.List;\n"
        "import static org.junit.Assert.assertTrue;\n"
        "public class App {\n"
        "    public void run() throws Exception {\n"
        "    }\n"
        "}\n"
    ))
    record = parse_source_file(path, "java")
    assert "java.util.List" in record["imports"]
    assert "org.junit.Assert.assertTrue" in record["imports"]


def test_rust_and_ruby(tmp_path):
    rust = parse_source_file(
        write(tmp_path, "lib.rs", "use std::collections::HashMap;\npub fn run() {}\n"), "rust")
    assert "std::collections::HashMap" in rust["imports"]
    assert "run" in rust["functions"]

    ruby = parse_source_file(
        write(tmp_path, "app.rb", "require 'json'\nrequire_relative 'helper'\ndef go; end\n"), "ruby")
    assert {"json", "helper"} <= set(ruby["imports"])
    assert "go" in ruby["functions"]


# --- repository scanning -----------------------------------------------------

def test_scan_skips_dependencies_and_generated_files(tmp_path):
    write(tmp_path, "src/main.py", "import os\n")
    write(tmp_path, "src/app.jsx", "import './main';\n")
    write(tmp_path, "node_modules/left-pad/index.js", "module.exports = 1;\n")
    write(tmp_path, ".git/config", "[core]\n")
    write(tmp_path, "dist/bundle.js", "var a=1;\n")
    write(tmp_path, "src/vendor.min.js", "var b=1;\n")
    write(tmp_path, "src/types.d.ts", "export type A = string;\n")
    write(tmp_path, "README.md", "# docs\n")

    paths = {f["path"] for f in scan_repo(str(tmp_path))}
    assert paths == {"src/main.py", "src/app.jsx"}


def test_scan_respects_max_files(tmp_path):
    for i in range(10):
        write(tmp_path, f"m{i}.py", "x = 1\n")
    assert len(scan_repo(str(tmp_path), max_files=4)) == 4


def test_scan_of_missing_directory_is_empty():
    assert scan_repo("/no/such/place/at/all") == []


def test_language_breakdown_is_ordered_by_count():
    files = [{"language": "python"}, {"language": "javascript"}, {"language": "python"}]
    assert list(language_breakdown(files).items())[0] == ("python", 2)


def test_known_extensions_cover_the_six_languages():
    assert {"python", "javascript", "typescript", "go", "java", "rust", "ruby"} <= set(LANGUAGES.values())


# --- graph construction ------------------------------------------------------

def test_js_relative_imports_resolve_to_real_files(tmp_path):
    write(tmp_path, "src/index.js", "import App from './App';\nimport cfg from './config/index.js';\n")
    write(tmp_path, "src/App.jsx", "import { api } from '../lib/api';\n")
    write(tmp_path, "src/config/index.js", "export default {};\n")
    write(tmp_path, "lib/api.ts", "export const api = 1;\n")

    graph = build_dependency_graph(scan_repo(str(tmp_path)), str(tmp_path))
    edges = {(e["source"], e["target"]) for e in graph["edges"]}

    assert ("src/index.js", "src/App.jsx") in edges            # extension inferred
    assert ("src/index.js", "src/config/index.js") in edges    # explicit index file
    assert ("src/App.jsx", "lib/api.ts") in edges              # ../ and .ts inferred


def test_js_directory_import_resolves_to_index(tmp_path):
    write(tmp_path, "a.js", "import x from './widgets';\n")
    write(tmp_path, "widgets/index.jsx", "export default 1;\n")
    graph = build_dependency_graph(scan_repo(str(tmp_path)), str(tmp_path))
    assert ("a.js", "widgets/index.jsx") in {(e["source"], e["target"]) for e in graph["edges"]}


def test_python_dotted_and_relative_imports_resolve(tmp_path):
    write(tmp_path, "pkg/__init__.py", "")
    write(tmp_path, "pkg/a.py", "from pkg.b import thing\nfrom .c import other\n")
    write(tmp_path, "pkg/b.py", "thing = 1\n")
    write(tmp_path, "pkg/c.py", "other = 2\n")

    graph = build_dependency_graph(scan_repo(str(tmp_path)), str(tmp_path))
    edges = {(e["source"], e["target"]) for e in graph["edges"]}
    assert ("pkg/a.py", "pkg/b.py") in edges
    assert ("pkg/a.py", "pkg/c.py") in edges


def test_external_packages_are_recorded_not_dropped(tmp_path):
    write(tmp_path, "a.js", "import React from 'react';\nimport { z } from '@scope/pkg/deep';\n")
    write(tmp_path, "b.py", "import flask\nimport os\n")

    graph = build_dependency_graph(scan_repo(str(tmp_path)), str(tmp_path))
    externals = {e["name"] for e in graph["externals"]}

    assert "react" in externals
    assert "@scope/pkg" in externals          # scope kept, subpath dropped
    assert "flask" in externals
    assert "os" not in externals              # stdlib is counted separately
    assert graph["metrics"]["stdlib_imports"] >= 1


def test_metrics_and_no_self_edges(tmp_path):
    write(tmp_path, "a.py", "import a\n")
    graph = build_dependency_graph(scan_repo(str(tmp_path)), str(tmp_path))
    assert graph["metrics"]["node_count"] == 1
    assert graph["metrics"]["edge_count"] == 0


def test_import_cycles_are_detected(tmp_path):
    write(tmp_path, "x.py", "from y import b\n")
    write(tmp_path, "y.py", "from x import a\n")
    graph = build_dependency_graph(scan_repo(str(tmp_path)), str(tmp_path))
    assert graph["metrics"]["cycle_count"] >= 1


def test_risk_score_comes_from_findings(tmp_path):
    write(tmp_path, "danger.py", "import os\n")
    findings = [{"file": "danger.py", "severity": "high"}]
    graph = build_dependency_graph(scan_repo(str(tmp_path)), str(tmp_path), findings)
    node = next(n for n in graph["nodes"] if n["id"] == "danger.py")
    assert node["risk_score"] == 1.0
    assert node["has_issue"] is True


def test_empty_file_list_is_handled():
    graph = build_dependency_graph([], "")
    assert graph["metrics"]["node_count"] == 0
    assert graph["nodes"] == []


# --- impact analysis ---------------------------------------------------------

def _diamond():
    """ui -> service -> core, and ui -> core directly."""
    graph = nx.DiGraph()
    graph.add_edges_from([
        ("ui.py", "service.py"),
        ("service.py", "core.py"),
        ("ui.py", "core.py"),
        ("orphan.py", "vendor.py"),
    ])
    return graph


def test_blast_radius_is_who_depends_on_the_target():
    """The old implementation mixed ancestors with descendants, so the answer
    included files the target depends on."""
    impact = impact_analysis(_diamond(), "core.py")
    assert set(impact["affected"]) == {"ui.py", "service.py"}
    assert set(impact["direct"]) == {"service.py", "ui.py"}
    assert impact["blast_radius"] == 2
    assert "vendor.py" not in impact["affected"]


def test_leaf_target_has_no_dependents():
    impact = impact_analysis(_diamond(), "ui.py")
    assert impact["affected"] == []
    assert impact["blast_radius"] == 0


def test_impact_on_unknown_target_is_empty_not_an_error():
    impact = impact_analysis(nx.DiGraph(), "nope.py")
    assert impact["blast_radius"] == 0
    assert impact["affected"] == []


def test_impact_matches_a_partial_path():
    impact = impact_analysis(_diamond(), "core")
    assert impact["target"] == "core.py"


def test_most_depended_on_ranks_by_dependents():
    ranked = most_depended_on(_diamond(), limit=3)
    assert ranked[0]["path"] == "core.py"
    assert ranked[0]["dependents"] == 2


@pytest.mark.parametrize("severity,expected", [
    ("critical", 1.0), ("high", 1.0), ("medium", 0.6), ("low", 0.3), ("weird", 0.4),
])
def test_severity_maps_to_risk(tmp_path, severity, expected):
    write(tmp_path, "f.py", "x = 1\n")
    graph = build_dependency_graph(
        scan_repo(str(tmp_path)), str(tmp_path), [{"file": "f.py", "severity": severity}]
    )
    assert graph["nodes"][0]["risk_score"] == expected
