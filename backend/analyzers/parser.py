"""Multi-language source parsing: imports, functions and size metrics.

Python is parsed with the real `ast` module. JavaScript, TypeScript, Go, Java,
Rust and Ruby are parsed with targeted regexes — enough to recover the import
graph without shipping a parser per language.

Every language returns the same record shape so downstream analysis
(graph builder, quality, architecture) is language agnostic:

    {"path", "imports", "lines", "functions", "language"}
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

# Directories that never contain first-party source worth graphing.
SKIP_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", "node_modules", ".venv", "venv",
    "env", "dist", "build", ".next", ".nuxt", "out", "target", "vendor",
    "coverage", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
    "site-packages", ".gradle", ".idea", ".vscode", "bower_components",
    ".terraform", "Pods", ".dart_tool", "bin", "obj",
}

# Suffix -> language label.
LANGUAGES = {
    ".py": "python", ".pyi": "python",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".go": "go",
    ".java": "java",
    ".rs": "rust",
    ".rb": "ruby",
}

# Skip minified/bundled artefacts: they are generated, huge, and meaningless here.
_GENERATED = re.compile(r"\.(min|bundle|chunk)\.[jt]sx?$|\.d\.ts$|-lock\.json$")

MAX_SOURCE_BYTES = 1_500_000

# --- JavaScript / TypeScript -------------------------------------------------
# import x from 'y'  |  import 'y'  |  export ... from 'y'  |  import('y')
_JS_IMPORT = re.compile(
    r"""(?:^|[\s;{}])
        (?:import|export)\s+(?:[^'"()]*?\sfrom\s+)?['"]([^'"\n]+)['"]
      | (?:^|[^\w.])import\s*\(\s*['"]([^'"\n]+)['"]\s*\)
      | (?:^|[^\w.])require\s*\(\s*['"]([^'"\n]+)['"]\s*\)
    """,
    re.VERBOSE | re.MULTILINE,
)
_JS_FUNC = re.compile(
    r"""(?:^|\s)(?:export\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)
      | (?:^|\s)(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*
        (?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>
      | (?:^|\s)class\s+([A-Za-z_$][\w$]*)
    """,
    re.VERBOSE | re.MULTILINE,
)

_GO_IMPORT_BLOCK = re.compile(r"import\s*\(([^)]*)\)", re.DOTALL)
_GO_IMPORT_ONE = re.compile(r"""^\s*import\s+(?:[\w.]+\s+)?["']([^"'\n]+)["']""", re.MULTILINE)
_GO_QUOTED = re.compile(r"""["']([^"'\n]+)["']""")
_GO_FUNC = re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)", re.MULTILINE)

_JAVA_IMPORT = re.compile(r"^\s*import\s+(?:static\s+)?([\w.*]+)\s*;", re.MULTILINE)
_JAVA_FUNC = re.compile(
    r"^\s*(?:public|private|protected|static|final|abstract|synchronized|\s)+"
    r"[\w<>\[\],.?\s]+\s+(\w+)\s*\([^)]*\)\s*(?:throws\s+[\w.,\s]+)?\{",
    re.MULTILINE,
)

_RUST_IMPORT = re.compile(r"^\s*use\s+([\w:{}*,\s]+?)\s*;", re.MULTILINE)
_RUST_FUNC = re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+(\w+)", re.MULTILINE)

_RUBY_IMPORT = re.compile(r"""^\s*require(?:_relative)?\s+['"]([^'"\n]+)['"]""", re.MULTILINE)
_RUBY_FUNC = re.compile(r"^\s*def\s+([\w?!=]+)", re.MULTILINE)


def _strip_js_noise(src: str) -> str:
    """Remove block/line comments so commented-out imports are not counted."""
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.DOTALL)
    src = re.sub(r"^\s*//.*$", "", src, flags=re.MULTILINE)
    return src


def _read(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_SOURCE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def _empty(path: str, language: str) -> dict:
    return {"path": path, "imports": [], "lines": 0, "functions": [], "language": language}


def _parse_python(source: str) -> tuple[list[str], list[str]]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return [], []

    imports: list[str] = []
    functions: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            # `from . import x` -> ".x"; `from .mod import x` -> ".mod.x";
            # `from ..pkg import x` -> "..pkg.x". Joining with an extra dot
            # here produced "..x" for the first form and broke resolution.
            dots = "." * (node.level or 0)
            module = node.module or ""
            for alias in node.names:
                if module:
                    imports.append(f"{dots}{module}.{alias.name}")
                else:
                    imports.append(f"{dots}{alias.name}" if dots else alias.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            functions.append(node.name)
    return imports, functions


def _parse_js(source: str) -> tuple[list[str], list[str]]:
    clean = _strip_js_noise(source)
    imports = [
        next(g for g in match.groups() if g)
        for match in _JS_IMPORT.finditer(clean)
    ]
    functions = [
        next(g for g in match.groups() if g)
        for match in _JS_FUNC.finditer(clean)
    ]
    return imports, functions


def _parse_go(source: str) -> tuple[list[str], list[str]]:
    imports: list[str] = []
    for block in _GO_IMPORT_BLOCK.findall(source):
        imports.extend(_GO_QUOTED.findall(block))
    imports.extend(_GO_IMPORT_ONE.findall(source))
    return imports, _GO_FUNC.findall(source)


def _parse_java(source: str) -> tuple[list[str], list[str]]:
    return _JAVA_IMPORT.findall(source), _JAVA_FUNC.findall(source)


def _parse_rust(source: str) -> tuple[list[str], list[str]]:
    imports = []
    for raw in _RUST_IMPORT.findall(source):
        imports.append(re.sub(r"\s+", "", raw))
    return imports, _RUST_FUNC.findall(source)


def _parse_ruby(source: str) -> tuple[list[str], list[str]]:
    return _RUBY_IMPORT.findall(source), _RUBY_FUNC.findall(source)


_PARSERS = {
    "python": _parse_python,
    "javascript": _parse_js,
    "typescript": _parse_js,
    "go": _parse_go,
    "java": _parse_java,
    "rust": _parse_rust,
    "ruby": _parse_ruby,
}


def parse_source_file(file_path: Path, language: str) -> dict:
    """Parse one file. Always returns a full record, even on failure."""
    source = _read(file_path)
    if source is None:
        return _empty(file_path.as_posix(), language)

    parser = _PARSERS.get(language)
    imports, functions = parser(source) if parser else ([], [])

    return {
        "path": file_path.as_posix(),
        "imports": sorted(set(i.strip() for i in imports if i and i.strip())),
        "lines": len(source.splitlines()),
        "functions": sorted(set(functions)),
        "language": language,
    }


# Kept for backward compatibility with the previous public API.
def parse_python_file(file_path: Path) -> dict:
    return parse_source_file(Path(file_path), "python")


def scan_repo(repo_path: str, max_files: int | None = None) -> list[dict]:
    """Walk a source tree and parse every supported file.

    Returns records with repo-relative `path`, sorted for deterministic output.
    """
    root = Path(repo_path)
    if not root.exists():
        return []

    records: list[dict] = []
    for path in sorted(root.rglob("*")):
        if max_files is not None and len(records) >= max_files:
            break
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue

        language = LANGUAGES.get(path.suffix.lower())
        if not language:
            continue
        if _GENERATED.search(path.name):
            continue

        record = parse_source_file(path, language)
        try:
            record["path"] = path.relative_to(root).as_posix()
        except ValueError:
            record["path"] = path.as_posix()
        records.append(record)

    return records


def language_breakdown(files: list[dict]) -> dict[str, int]:
    """File count per language — used by the UI and the summary."""
    counts: dict[str, int] = {}
    for f in files:
        lang = f.get("language") or "other"
        counts[lang] = counts.get(lang, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: -kv[1]))
