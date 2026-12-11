"""Tests for manifest parsing and OSV correlation. No network access."""

import json

import pytest

from backend.analyzers import dependencies as deps


# --- CVSS --------------------------------------------------------------------
# Expected values are the published base scores for each vector.

@pytest.mark.parametrize("vector,expected", [
    ("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H", 9.8),
    ("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:H", 7.5),
    ("CVSS:3.1/AV:N/AC:L/PR:N/UI:R/S:C/C:L/I:L/A:N", 6.1),
    ("CVSS:3.1/AV:N/AC:H/PR:N/UI:N/S:U/C:H/I:N/A:N", 5.9),
    ("CVSS:3.1/AV:L/AC:L/PR:L/UI:N/S:U/C:H/I:H/A:H", 7.8),
    ("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:L/I:N/A:N", 5.3),
    ("CVSS:3.1/AV:P/AC:H/PR:H/UI:R/S:U/C:N/I:N/A:L", 1.6),
    ("CVSS:3.0/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H", 9.8),
])
def test_cvss_base_score_matches_published_values(vector, expected):
    assert deps.cvss_base_score(vector) == expected


@pytest.mark.parametrize("bad", ["", "not a vector", "CVSS:2.0/AV:N", "CVSS:3.1/AV:X/AC:L"])
def test_cvss_rejects_unusable_vectors(bad):
    assert deps.cvss_base_score(bad) is None


@pytest.mark.parametrize("score,label", [
    (10.0, "critical"), (9.0, "critical"), (8.9, "high"), (7.0, "high"),
    (6.9, "medium"), (4.0, "medium"), (3.9, "low"), (0.1, "low"), (0.0, "none"),
])
def test_severity_bands(score, label):
    assert deps.severity_from_score(score) == label


def test_severity_prefers_cvss_over_database_label():
    vuln = {
        "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}],
        "database_specific": {"severity": "LOW"},
    }
    assert deps._vuln_severity(vuln) == ("critical", 9.8)


def test_severity_falls_back_to_database_label():
    assert deps._vuln_severity({"database_specific": {"severity": "MODERATE"}}) == ("medium", None)


def test_severity_is_unknown_when_absent():
    assert deps._vuln_severity({"id": "GHSA-x"}) == ("unknown", None)


# --- manifest parsing --------------------------------------------------------

def test_requirements_parsing_keeps_versions_clean():
    """The old parser turned `flask>=3.0` into the version `"=3.0"`."""
    text = (
        "# comment\n"
        "flask==3.0.3\n"
        "requests>=2.31,<3\n"
        "django[argon2]==5.0.1\n"
        "numpy~=1.26.0 ; python_version>='3.10'\n"
        "-e .\n"
        "https://example.com/pkg.tar.gz\n"
        "\n"
    )
    parsed = dict(deps.parse_requirements(text))
    assert parsed["flask"] == "3.0.3"
    assert parsed["django"] == "5.0.1"
    # Not pinned with ==, so no version is claimed rather than a wrong one.
    assert parsed["requests"] == ""
    assert parsed["numpy"] == ""
    assert "-e" not in parsed
    for version in parsed.values():
        assert not version.startswith(("=", "<", ">", "~", "^"))


def test_package_json_parsing_strips_range_operators():
    text = json.dumps({
        "dependencies": {"react": "^19.0.0", "lodash": "~4.17.21", "axios": "*"},
        "devDependencies": {"vite": ">=8.0.0 <9"},
    })
    parsed = dict(deps.parse_package_json(text))
    assert parsed["react"] == "19.0.0"
    assert parsed["lodash"] == "4.17.21"
    assert parsed["vite"] == "8.0.0"
    assert parsed["axios"] == ""


def test_package_lock_v3_gives_exact_versions():
    text = json.dumps({
        "lockfileVersion": 3,
        "packages": {
            "": {"name": "root"},
            "node_modules/lodash": {"version": "4.17.11"},
            "node_modules/@scope/pkg": {"version": "1.2.3"},
        },
    })
    parsed = dict(deps.parse_package_lock(text))
    assert parsed["lodash"] == "4.17.11"
    assert parsed["@scope/pkg"] == "1.2.3"


def test_package_lock_v1_walks_nested_dependencies():
    text = json.dumps({
        "lockfileVersion": 1,
        "dependencies": {
            "a": {"version": "1.0.0", "dependencies": {"b": {"version": "2.0.0"}}},
        },
    })
    parsed = dict(deps.parse_package_lock(text))
    assert parsed == {"a": "1.0.0", "b": "2.0.0"}


def test_go_mod_parsing():
    text = (
        "module example.com/app\n\ngo 1.22\n\n"
        "require (\n"
        "    github.com/gin-gonic/gin v1.9.1\n"
        "    golang.org/x/net v0.17.0 // indirect\n"
        ")\n"
        "require github.com/spf13/cobra v1.8.0\n"
    )
    parsed = dict(deps.parse_go_mod(text))
    assert parsed["github.com/gin-gonic/gin"] == "1.9.1"
    assert parsed["golang.org/x/net"] == "0.17.0"
    assert parsed["github.com/spf13/cobra"] == "1.8.0"
    assert "example.com/app" not in parsed


def test_cargo_lock_parsing():
    text = (
        '[[package]]\nname = "serde"\nversion = "1.0.197"\n\n'
        '[[package]]\nname = "tokio"\nversion = "1.36.0"\n'
    )
    assert dict(deps.parse_cargo_lock(text)) == {"serde": "1.0.197", "tokio": "1.36.0"}


@pytest.mark.parametrize("bad", ["", "not json", "{", "[]"])
def test_parsers_tolerate_garbage(bad):
    assert deps.parse_package_json(bad) == []
    assert deps.parse_package_lock(bad) == []


# --- collection --------------------------------------------------------------

def test_collect_prefers_lockfile_and_skips_vendored_trees(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"lodash": "^4.0.0"}}))
    (tmp_path / "package-lock.json").write_text(json.dumps({
        "lockfileVersion": 3, "packages": {"node_modules/lodash": {"version": "4.17.11"}},
    }))
    nested = tmp_path / "node_modules" / "junk"
    nested.mkdir(parents=True)
    (nested / "package.json").write_text(json.dumps({"dependencies": {"ignored": "1.0.0"}}))

    collected = deps.collect_dependencies(str(tmp_path))
    names = {c["name"]: c["version"] for c in collected}
    assert names == {"lodash": "4.17.11"}  # exact lock version, vendored tree skipped


def test_collect_handles_multiple_ecosystems(tmp_path):
    (tmp_path / "requirements.txt").write_text("flask==3.0.3\n")
    (tmp_path / "go.mod").write_text("module m\nrequire github.com/x/y v1.0.0\n")
    collected = deps.collect_dependencies(str(tmp_path))
    assert {c["ecosystem"] for c in collected} == {"PyPI", "Go"}


def test_collect_on_empty_tree(tmp_path):
    assert deps.collect_dependencies(str(tmp_path)) == []


# --- scan orchestration (OSV mocked) ----------------------------------------

CRITICAL = "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"


@pytest.fixture
def fake_osv(monkeypatch):
    """Replace the HTTP layer; record what would have been sent."""
    sent = []

    def _post(url, payload):
        sent.append((url, payload))
        if url == deps.OSV_BATCH_URL:
            results = []
            for query in payload["queries"]:
                name = query["package"]["name"]
                results.append({"vulns": [{"id": "GHSA-fake"}]} if name == "lodash" else {})
            return {"results": results}
        return {"vulns": [{
            "id": "GHSA-fake",
            "aliases": ["CVE-2021-23337"],
            "summary": "Command injection in lodash",
            "severity": [{"type": "CVSS_V3", "score": CRITICAL}],
            "affected": [{
                "package": {"name": "lodash", "ecosystem": "npm"},
                "ranges": [{"events": [{"introduced": "0"}, {"fixed": "4.17.21"}]}],
            }],
        }]}

    monkeypatch.setattr(deps, "_post", _post)
    return sent


def test_scan_reports_real_severity_and_fix(tmp_path, fake_osv):
    (tmp_path / "package-lock.json").write_text(json.dumps({
        "lockfileVersion": 3,
        "packages": {
            "node_modules/lodash": {"version": "4.17.11"},
            "node_modules/react": {"version": "19.0.0"},
        },
    }))
    report = deps.scan_dependencies(str(tmp_path))

    assert report["scanned"] == 2
    assert report["vulnerable"] == 1
    assert report["complete"] is True

    finding = report["findings"][0]
    assert finding["name"] == "lodash"
    assert finding["severity"] == "critical"   # was hardcoded "medium" before
    assert finding["cvss"] == 9.8
    assert finding["fixed_in"] == ["4.17.21"]
    assert "CVE-2021-23337" in finding["cve_ids"]


def test_scan_sends_exact_versions_to_osv(tmp_path, fake_osv):
    """Regression guard for the malformed-version bug."""
    (tmp_path / "requirements.txt").write_text("flask==3.0.3\nrequests>=2.31\n")
    deps.scan_dependencies(str(tmp_path))

    batch = [p for url, p in fake_osv if url == deps.OSV_BATCH_URL][0]
    by_name = {q["package"]["name"]: q for q in batch["queries"]}
    assert by_name["flask"]["version"] == "3.0.3"
    # Unpinned: no version key at all, rather than a malformed one.
    assert "version" not in by_name["requests"]


def test_scan_marks_itself_incomplete_when_osv_is_down(tmp_path, monkeypatch):
    """An outage must not look like a clean bill of health."""
    monkeypatch.setattr(deps, "_post", lambda url, payload: None)
    (tmp_path / "requirements.txt").write_text("flask==3.0.3\n")
    report = deps.scan_dependencies(str(tmp_path))
    assert report["complete"] is False
    assert report["findings"] == []
    assert report["scanned"] == 1


def test_scan_counts_unpinned_dependencies(tmp_path, fake_osv):
    (tmp_path / "requirements.txt").write_text("flask\nrequests>=2\ndjango==5.0.1\n")
    report = deps.scan_dependencies(str(tmp_path))
    assert report["unpinned"] == 2
    assert report["ecosystems"] == {"PyPI": 3}


def test_scan_on_project_without_manifests(tmp_path):
    (tmp_path / "main.py").write_text("print(1)\n")
    report = deps.scan_dependencies(str(tmp_path))
    assert report == {
        "findings": [], "scanned": 0, "complete": True,
        "ecosystems": {}, "unpinned": 0, "vulnerable": 0,
    }


@pytest.mark.parametrize("value,ok", [
    ("4.17.21", True),
    ("2.32.4", True),
    ("1.0", True),
    ("v3.1.3", True),
    ("c45d7c49ea75133e52ab22a8e9e13173938e36ff", False),  # git commit SHA
    ("74ea7cf7a6a27a4eeb2ae24e162bcc942a6706d5", False),
    ("abcdef0", False),
    ("", False),
    ("latest", False),
])
def test_fixed_in_filters_commit_hashes(value, ok):
    assert deps._looks_like_version(value) is ok


def test_fixed_versions_drops_shas():
    vuln = {"affected": [{
        "package": {"name": "requests", "ecosystem": "PyPI"},
        "ranges": [{"events": [
            {"introduced": "0"},
            {"fixed": "2.32.4"},
            {"fixed": "c45d7c49ea75133e52ab22a8e9e13173938e36ff"},
        ]}],
    }]}
    assert deps._fixed_versions(vuln, "requests") == ["2.32.4"]
