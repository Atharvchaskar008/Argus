"""Dependency manifest parsing and CVE correlation against OSV.dev.

Three things were wrong with the previous implementation and all three are
fixed here.

1. **Versions were mangled.** `re.split(r"[>=<!~^]", line, maxsplit=1)` eats
   only the first operator, so `flask>=3.0` produced the version `"=3.0"`.
   OSV does not reject that -- it stops filtering by version and returns the
   package's entire advisory history, so a fully patched dependency reported
   exactly the same CVEs as a years-old one.
2. **Severity was invented.** Every finding was labelled `"medium"` while the
   real CVSS data in the response was discarded.
3. **Failures were silent.** `except Exception: pass` meant an OSV outage
   looked identical to a clean repository. Scans now report completeness.

One batched request covers up to 1000 packages; only packages that actually
have advisories are then fetched in detail.
"""

from __future__ import annotations

import json
import logging
import math
import re
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger("argus.dependencies")

OSV_BATCH_URL = "https://api.osv.dev/v1/querybatch"
OSV_QUERY_URL = "https://api.osv.dev/v1/query"

HTTP_TIMEOUT = 20
BATCH_SIZE = 500
MAX_DETAIL_LOOKUPS = 40
MAX_PACKAGES = 1500
MAX_CVE_IDS = 6

_PY_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?\s*(.*)$")
_PY_PIN = re.compile(r"==\s*([A-Za-z0-9][A-Za-z0-9.!+*-]*)")
_SEMVER = re.compile(r"(\d+(?:\.\d+){0,2}(?:[-+][0-9A-Za-z.-]+)?)")

SEVERITY_BANDS = (
    (9.0, "critical"),
    (7.0, "high"),
    (4.0, "medium"),
    (0.1, "low"),
)

_DB_SEVERITY = {
    "CRITICAL": "critical",
    "HIGH": "high",
    "MODERATE": "medium",
    "MEDIUM": "medium",
    "LOW": "low",
}


# --------------------------------------------------------------------------- #
# CVSS v3.x base score
# --------------------------------------------------------------------------- #

_AV = {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.20}
_AC = {"L": 0.77, "H": 0.44}
_PR_UNCHANGED = {"N": 0.85, "L": 0.62, "H": 0.27}
_PR_CHANGED = {"N": 0.85, "L": 0.68, "H": 0.50}
_UI = {"N": 0.85, "R": 0.62}
_CIA = {"H": 0.56, "L": 0.22, "N": 0.00}


def _roundup(value: float) -> float:
    """CVSS 3.1 Appendix A roundup: ceiling to one decimal place."""
    scaled = int(round(value * 100_000))
    if scaled % 10_000 == 0:
        return scaled / 100_000.0
    return (math.floor(scaled / 10_000) + 1) / 10.0


def cvss_base_score(vector: str) -> float | None:
    """Compute a CVSS v3.x base score from its vector string."""
    if not vector or "CVSS:3" not in vector:
        return None
    metrics = {}
    for part in vector.split("/")[1:]:
        key, _, value = part.partition(":")
        if key and value:
            metrics[key] = value
    try:
        scope_changed = metrics["S"] == "C"
        av = _AV[metrics["AV"]]
        ac = _AC[metrics["AC"]]
        pr = (_PR_CHANGED if scope_changed else _PR_UNCHANGED)[metrics["PR"]]
        ui = _UI[metrics["UI"]]
        conf, integ, avail = _CIA[metrics["C"]], _CIA[metrics["I"]], _CIA[metrics["A"]]
    except KeyError:
        return None

    iss = 1 - ((1 - conf) * (1 - integ) * (1 - avail))
    if scope_changed:
        impact = 7.52 * (iss - 0.029) - 3.25 * ((iss - 0.02) ** 15)
    else:
        impact = 6.42 * iss
    if impact <= 0:
        return 0.0

    exploitability = 8.22 * av * ac * pr * ui
    raw = (impact + exploitability) * (1.08 if scope_changed else 1.0)
    return _roundup(min(raw, 10.0))


def severity_from_score(score: float | None) -> str | None:
    if score is None:
        return None
    for threshold, label in SEVERITY_BANDS:
        if score >= threshold:
            return label
    return "none"


def _vuln_severity(vuln: dict) -> tuple[str, float | None]:
    """Best available severity for one OSV advisory."""
    best: float | None = None
    for entry in vuln.get("severity") or []:
        score = cvss_base_score(entry.get("score", ""))
        if score is not None:
            best = score if best is None else max(best, score)

    for affected in vuln.get("affected") or []:
        for entry in affected.get("severity") or []:
            score = cvss_base_score(entry.get("score", ""))
            if score is not None:
                best = score if best is None else max(best, score)

    if best is not None:
        return severity_from_score(best) or "medium", best

    raw = (vuln.get("database_specific") or {}).get("severity")
    if isinstance(raw, str) and raw.upper() in _DB_SEVERITY:
        return _DB_SEVERITY[raw.upper()], None
    for affected in vuln.get("affected") or []:
        raw = (affected.get("ecosystem_specific") or {}).get("severity")
        if isinstance(raw, str) and raw.upper() in _DB_SEVERITY:
            return _DB_SEVERITY[raw.upper()], None
    return "unknown", None


_COMMIT_SHA = re.compile(r"^[0-9a-f]{7,40}$", re.IGNORECASE)


def _looks_like_version(value: str) -> bool:
    """Filter out the git commit SHAs OSV lists for some ecosystems.

    A "fixed" event can carry a commit hash rather than a release, which is
    useless advice for someone pinning a dependency.
    """
    if not value or len(value) > 40:
        return False
    if _COMMIT_SHA.match(value) and not any(ch == "." for ch in value):
        return False
    return any(ch.isdigit() for ch in value)


def _fixed_versions(vuln: dict, package: str) -> list[str]:
    fixed: list[str] = []
    for affected in vuln.get("affected") or []:
        name = (affected.get("package") or {}).get("name", "")
        if name and name.lower() != package.lower():
            continue
        for rng in affected.get("ranges") or []:
            for event in rng.get("events") or []:
                if event.get("fixed"):
                    fixed.append(event["fixed"])
    seen: list[str] = []
    for version in fixed:
        if version not in seen and _looks_like_version(version):
            seen.append(version)
    return seen[:3]


# --------------------------------------------------------------------------- #
# Manifest parsing
# --------------------------------------------------------------------------- #

def _normalise_version(raw: str) -> str:
    """Reduce a version range to a concrete version OSV can filter on."""
    if not raw:
        return ""
    match = _SEMVER.search(raw.strip())
    return match.group(1) if match else ""


def parse_requirements(text: str) -> list[tuple[str, str]]:
    """Parse requirements.txt. Only `==` pins give a usable version."""
    found: list[tuple[str, str]] = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-") or "://" in line:
            continue
        line = line.split(";", 1)[0].strip()  # drop environment markers
        match = _PY_NAME.match(line)
        if not match:
            continue
        name = match.group(1)
        rest = match.group(3) or ""
        pin = _PY_PIN.search(rest)
        version = _normalise_version(pin.group(1)) if pin else ""
        found.append((name, version))
    return found


def parse_package_json(text: str) -> list[tuple[str, str]]:
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    deps: dict[str, str] = {}
    for key in ("dependencies", "devDependencies", "optionalDependencies"):
        section = data.get(key)
        if isinstance(section, dict):
            deps.update({k: v for k, v in section.items() if isinstance(v, str)})
    return [(name, _normalise_version(spec)) for name, spec in deps.items()]


def parse_package_lock(text: str) -> list[tuple[str, str]]:
    """package-lock.json carries exact resolved versions, so prefer it."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []

    found: list[tuple[str, str]] = []
    packages = data.get("packages")
    if isinstance(packages, dict):  # lockfileVersion 2/3
        for path, meta in packages.items():
            if not path or not isinstance(meta, dict):
                continue
            name = path.split("node_modules/")[-1]
            version = meta.get("version")
            if name and isinstance(version, str):
                found.append((name, version))
    dependencies = data.get("dependencies")
    if isinstance(dependencies, dict) and not found:  # lockfileVersion 1
        def walk(node: dict):
            for name, meta in node.items():
                if not isinstance(meta, dict):
                    continue
                version = meta.get("version")
                if isinstance(version, str):
                    found.append((name, version))
                nested = meta.get("dependencies")
                if isinstance(nested, dict):
                    walk(nested)
        walk(dependencies)
    return found


def parse_go_mod(text: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    in_block = False
    for line in text.splitlines():
        line = line.split("//", 1)[0].strip()
        if line.startswith("require ("):
            in_block = True
            continue
        if in_block and line == ")":
            in_block = False
            continue
        if line.startswith("require "):
            line = line[len("require "):].strip()
        elif not in_block:
            continue
        parts = line.split()
        if len(parts) >= 2 and "/" in parts[0]:
            found.append((parts[0], parts[1].lstrip("v")))
    return found


def parse_cargo_lock(text: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    name = None
    for line in text.splitlines():
        line = line.strip()
        if line == "[[package]]":
            name = None
        elif line.startswith("name ="):
            name = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("version =") and name:
            found.append((name, line.split("=", 1)[1].strip().strip('"')))
            name = None
    return found


def parse_pyproject(text: str) -> list[tuple[str, str]]:
    """Best-effort PEP 621 / Poetry dependency extraction without a TOML dep."""
    found: list[tuple[str, str]] = []
    section = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped.strip("[]")
            continue
        if not stripped or stripped.startswith("#"):
            continue
        if section == "project" or (section or "").endswith("dependencies"):
            for item in re.findall(r'"([^"]+)"', stripped):
                if "://" in item:
                    continue
                match = _PY_NAME.match(item)
                if match and match.group(1).lower() != "python":
                    pin = _PY_PIN.search(match.group(3) or "")
                    found.append((match.group(1), _normalise_version(pin.group(1)) if pin else ""))
            if "=" in stripped and section and "poetry" in section:
                name = stripped.split("=", 1)[0].strip().strip('"')
                if name and name.lower() != "python" and not name.startswith("["):
                    version = _normalise_version(stripped.split("=", 1)[1])
                    found.append((name, version))
    return found


MANIFESTS = (
    ("package-lock.json", "npm", parse_package_lock),
    ("requirements.txt", "PyPI", parse_requirements),
    ("package.json", "npm", parse_package_json),
    ("pyproject.toml", "PyPI", parse_pyproject),
    ("go.mod", "Go", parse_go_mod),
    ("Cargo.lock", "crates.io", parse_cargo_lock),
)


def collect_dependencies(repo_path: str) -> list[dict]:
    """Find manifests anywhere in the tree and extract (ecosystem, name, version)."""
    root = Path(repo_path)
    skip = {"node_modules", ".git", "venv", ".venv", "dist", "build", "vendor", "target"}

    seen: set[tuple[str, str, str]] = set()
    collected: list[dict] = []
    have_lock: set[Path] = set()

    for filename, ecosystem, parser in MANIFESTS:
        for path in sorted(root.rglob(filename)):
            if any(part in skip for part in path.relative_to(root).parts[:-1]):
                continue
            # A lockfile is authoritative for its directory; skip package.json there.
            if filename == "package-lock.json":
                have_lock.add(path.parent)
            elif filename == "package.json" and path.parent in have_lock:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for name, version in parser(text):
                if not name:
                    continue
                key = (ecosystem, name.lower(), version)
                if key in seen:
                    continue
                seen.add(key)
                collected.append({
                    "name": name,
                    "version": version,
                    "ecosystem": ecosystem,
                    "manifest": path.relative_to(root).as_posix(),
                })
                if len(collected) >= MAX_PACKAGES:
                    return collected
    return collected


# --------------------------------------------------------------------------- #
# OSV correlation
# --------------------------------------------------------------------------- #

def _post(url: str, payload: dict) -> dict | None:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "Argus/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            return json.loads(response.read().decode())
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError,
            json.JSONDecodeError) as exc:
        log.warning("OSV request failed (%s): %s", url, exc)
        return None


def _batch_query(packages: list[dict]) -> tuple[list[int], bool]:
    """Return indices of packages with advisories, and whether the scan completed."""
    hits: list[int] = []
    complete = True

    for start in range(0, len(packages), BATCH_SIZE):
        chunk = packages[start:start + BATCH_SIZE]
        queries = []
        for pkg in chunk:
            query: dict = {"package": {"name": pkg["name"], "ecosystem": pkg["ecosystem"]}}
            if pkg["version"]:
                query["version"] = pkg["version"]
            queries.append(query)

        data = _post(OSV_BATCH_URL, {"queries": queries})
        if data is None:
            complete = False
            continue
        for offset, result in enumerate(data.get("results") or []):
            if result.get("vulns"):
                hits.append(start + offset)
    return hits, complete


def _detail_query(pkg: dict) -> dict | None:
    query: dict = {"package": {"name": pkg["name"], "ecosystem": pkg["ecosystem"]}}
    if pkg["version"]:
        query["version"] = pkg["version"]
    return _post(OSV_QUERY_URL, query)


def scan_dependencies(repo_path: str) -> dict:
    """Correlate every declared dependency against OSV.

    Returns ``{findings, scanned, complete, ecosystems, unpinned}``.
    ``complete`` is False when OSV could not be reached, so the UI can say
    "scan incomplete" instead of implying the project is clean.
    """
    packages = collect_dependencies(repo_path)
    if not packages:
        return {
            "findings": [], "scanned": 0, "complete": True,
            "ecosystems": {}, "unpinned": 0, "vulnerable": 0,
        }

    ecosystems: dict[str, int] = {}
    for pkg in packages:
        ecosystems[pkg["ecosystem"]] = ecosystems.get(pkg["ecosystem"], 0) + 1
    unpinned = sum(1 for pkg in packages if not pkg["version"])

    hit_indices, complete = _batch_query(packages)
    targets = [packages[i] for i in hit_indices[:MAX_DETAIL_LOOKUPS]]

    findings: list[dict] = []
    if targets:
        with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
            responses = list(pool.map(_detail_query, targets))

        for pkg, data in zip(targets, responses):
            if data is None:
                complete = False
                continue
            vulns = data.get("vulns") or []
            if not vulns:
                continue

            worst = "unknown"
            worst_score: float | None = None
            rank = {"critical": 4, "high": 3, "medium": 2, "low": 1, "unknown": 0, "none": 0}
            ids: list[str] = []
            summary = ""
            fixes: list[str] = []

            for vuln in vulns:
                severity, score = _vuln_severity(vuln)
                if rank.get(severity, 0) > rank.get(worst, 0):
                    worst, worst_score, summary = severity, score, vuln.get("summary") or ""
                elif worst_score is not None and score is not None and score > worst_score:
                    worst_score = score
                identifier = vuln.get("id")
                aliases = [a for a in (vuln.get("aliases") or []) if a.startswith("CVE-")]
                for candidate in (aliases or ([identifier] if identifier else [])):
                    if candidate and candidate not in ids:
                        ids.append(candidate)
                for fix in _fixed_versions(vuln, pkg["name"]):
                    if fix not in fixes:
                        fixes.append(fix)

            findings.append({
                "name": pkg["name"],
                "version": pkg["version"] or "unpinned",
                "ecosystem": pkg["ecosystem"],
                "manifest": pkg["manifest"],
                "severity": worst,
                "cvss": worst_score,
                "cve_ids": ids[:MAX_CVE_IDS],
                "vuln_count": len(vulns),
                "summary": (summary or "")[:300],
                "fixed_in": fixes,
            })

    order = {"critical": 0, "high": 1, "medium": 2, "low": 3, "unknown": 4, "none": 5}
    findings.sort(key=lambda f: (order.get(f["severity"], 9), -(f["cvss"] or 0), f["name"]))

    return {
        "findings": findings,
        "scanned": len(packages),
        "complete": complete,
        "ecosystems": ecosystems,
        "unpinned": unpinned,
        "vulnerable": len(findings),
    }
