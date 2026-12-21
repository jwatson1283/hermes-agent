"""heycai-clinic-skills: catalog metadata, schema validation, duplicate handling and discovery.

Covers the entry in `plugin-catalog/heycai-clinic-skills.yaml` against the structural schema
(`scripts/validate_plugin_catalog.py`) and the runtime catalog parser (`hermes_cli.plugin_catalog`),
guards the catalog-wide uniqueness invariant that makes name lookup unambiguous, and exercises the
discovery surface a user hits (`hermes plugins search` / `hermes plugins info`).

The entry is data-only (plugin-catalog/**); the plugin source is not vendored here. The package is a
skills-only Portable Agent Plugins v1 bundle (plugin.json + skills/) with no code, MCP server or
hooks, so the capability assertions pin the empty surface the entry declares. A capabilities or pin
bump is a catalog PR and must update PINNED_SHA here.

The duplicate check is a guard on the real catalog (all entries, all validated). The structural
validator and runtime parser do not reject duplicates today, so a future dedupe/validation change
should extend the entry path — this test pins the invariant the catalog depends on.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import string
from pathlib import Path

import hermes_yaml as yaml
import pytest

from hermes_cli import plugin_catalog as pc

REPO_ROOT = Path(__file__).resolve().parents[2]
CATALOG_DIR = REPO_ROOT / "plugin-catalog"
ENTRY_PATH = CATALOG_DIR / "heycai-clinic-skills.yaml"
VALIDATOR_PATH = REPO_ROOT / "scripts" / "validate_plugin_catalog.py"

PIN_SHA = "8866afdaf42213c89e3a53e73c8d9dd6c4a24a24"
REPO = "https://github.com/heycai-ai/skills"


def _entry() -> dict:
    return yaml.safe_load(ENTRY_PATH.read_text(encoding="utf-8"))


def _validator():
    """Load scripts/validate_plugin_catalog.py as a module (it is a script, not a package)."""
    spec = importlib.util.spec_from_file_location(
        "validate_plugin_catalog_under_test",
        VALIDATOR_PATH,
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_entry(directory: Path, filename: str, name: str, sha: str) -> None:
    data = {
        "name": name,
        "repo": REPO,
        "sha": sha,
        "description": "Test entry.",
        "maintainer": "test",
        "tier": "community",
        "capabilities": {
            "provides_tools": [],
            "provides_hooks": [],
            "provides_middleware": [],
            "requires_env": [],
        },
    }
    (directory / filename).write_text(yaml.safe_dump(data), encoding="utf-8")


@pytest.fixture(scope="module")
def entry():
    entries = pc.load_catalog(CATALOG_DIR)
    matches = [e for e in entries if e.name == "heycai-clinic-skills"]
    assert len(matches) == 1, (
        "expected exactly one catalog row for heycai-clinic-skills"
    )
    return matches[0]


def test_entry_parses_the_pinned_metadata(entry):
    assert entry.name == "heycai-clinic-skills"
    assert entry.title == "HeyCAi Clinic Skills"
    assert entry.repo == REPO
    assert entry.sha == PIN_SHA
    assert len(entry.sha) == 40 and all(c in string.hexdigits for c in entry.sha)
    assert entry.version == "1.0.1"
    assert entry.requires_hermes == ">=0.22.0"
    assert entry.maintainer == "HeyCAi"
    assert entry.tier == "community"
    assert entry.category == "tools"
    assert (
        entry.readme is True
    )  # docs render the pinned README unless an entry opts out
    assert entry.platforms == []  # empty = every OS
    assert entry.docs_url == "https://github.com/heycai-ai/skills#hermes-agent"
    assert entry.image == ""
    assert entry.screenshots == []
    assert (
        entry.install_identifier == REPO
    )  # no subdir: the repo root is the plugin package


def test_entry_has_no_unknown_top_level_keys():
    """An unknown key would be silently ignored by the runtime parser; the validator warns so it is
    caught before it becomes a field the entry claims but does not ship."""
    errors, warnings = _validator().validate_entry(_entry())
    assert errors == []
    assert warnings == []


def test_entry_passes_the_standalone_validator():
    """Run the real CLI entry point in-process (no subprocess: the repo's home-I/O guard trips on its
    own CLI-launcher introspection for every subprocess in this environment)."""
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        rc = _validator().main([str(ENTRY_PATH)])
    output = stdout.getvalue()
    assert rc == 0, output
    assert "OK: 1 file(s) valid" in output


def test_entry_loads_through_the_runtime_parser(entry):
    assert entry.name == "heycai-clinic-skills"
    assert entry.sha == PIN_SHA
    assert entry.version == "1.0.1"
    assert entry.requires_hermes == ">=0.22.0"
    assert entry.tier == "community"
    assert entry.category == "tools"
    assert entry.readme is True
    assert entry.platforms == []
    assert entry.capabilities.provides_tools == []
    assert entry.capabilities.provides_hooks == []
    assert entry.capabilities.provides_middleware == []
    assert entry.capabilities.requires_env == []


def test_entry_declares_no_runtime_capabilities(entry):
    # The package is skills only: no plugin code, no MCP server, no hooks, no env vars.
    caps = entry.capabilities
    assert caps.provides_tools == []
    assert caps.provides_hooks == []
    assert caps.provides_middleware == []
    assert caps.requires_env == []
    description = entry.description.lower()
    assert "skills only" in description
    assert "no plugin code" in description
    assert "no mcp server" in description
    assert "no hooks" in description


def test_entry_is_not_on_the_kill_list(entry):
    assert pc.find_removed(entry.name, CATALOG_DIR) is None
    assert pc.find_removed(entry.repo, CATALOG_DIR) is None


def test_catalog_has_exactly_one_entry_for_this_plugin(entry):
    entries = pc.load_catalog(CATALOG_DIR)
    matches = [e for e in entries if e.name == "heycai-clinic-skills"]
    assert len(matches) == 1
    assert matches[0].sha == PIN_SHA
    assert matches[0].capabilities.provides_tools == []
    lookup = pc.get_catalog_entry("heycai-clinic-skills", CATALOG_DIR)
    assert lookup is not None
    assert lookup.sha == PIN_SHA


def test_catalog_names_are_unique():
    """get_catalog_entry() returns the first match, so duplicate names would be ambiguous."""
    entries = pc.load_catalog(CATALOG_DIR)
    names = [entry.name for entry in entries]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == [], f"duplicate catalog entries: {duplicates}"


def test_duplicate_names_are_not_deduplicated_by_the_parser(tmp_path):
    """load_catalog() returns every valid file and get_catalog_entry() takes the first, so two entries
    with one name are silently ambiguous. The catalog-wide uniqueness test above is what prevents that
    in the shipped catalog; the parser itself does not dedupe."""
    _write_entry(tmp_path, "a.yaml", "dup-plugin", "a" * 40)
    _write_entry(tmp_path, "b.yaml", "dup-plugin", "b" * 40)
    entries = pc.load_catalog(tmp_path)
    assert [e.name for e in entries] == ["dup-plugin", "dup-plugin"]
    lookup = pc.get_catalog_entry("dup-plugin", tmp_path)
    assert lookup is not None
    assert lookup.sha == "a" * 40


def test_plugin_search_finds_the_entry_by_name_and_topic():
    entries = pc.load_catalog(CATALOG_DIR)
    heycai = pc.filter_entries(entries, "heycai")
    assert [e.name for e in heycai] == ["heycai-clinic-skills"]
    receptionist = pc.filter_entries(entries, "receptionist")
    assert [e.name for e in receptionist] == ["heycai-clinic-skills"]
    clinic = {e.name for e in pc.filter_entries(entries, "clinic")}
    assert "heycai-clinic-skills" in clinic


def test_plugins_search_json_exposes_the_entry(monkeypatch, capsys):
    from hermes_cli import plugins_cmd_catalog as pcc

    monkeypatch.setattr(pcc, "load_catalog_live", lambda: pc.load_catalog(CATALOG_DIR))
    pcc.cmd_search("heycai", json_output=True)
    payload = json.loads(capsys.readouterr().out)
    assert payload["query"] == "heycai"
    assert len(payload["results"]) == 1
    result = payload["results"][0]
    assert result["name"] == "heycai-clinic-skills"
    assert result["sha"] == PIN_SHA
    assert result["version"] == "1.0.1"
    assert result["capabilities"] == {
        "provides_tools": [],
        "provides_hooks": [],
        "provides_middleware": [],
        "requires_env": [],
    }


def test_plugins_info_resolves_the_pinned_entry(monkeypatch, capsys):
    from hermes_cli import plugins_cmd_catalog as pcc

    monkeypatch.setattr(pc, "load_catalog_live", lambda: pc.load_catalog(CATALOG_DIR))
    monkeypatch.setattr(pcc, "find_removed", lambda *args, **kwargs: None)
    pcc.cmd_info("heycai-clinic-skills")
    out = capsys.readouterr().out
    assert "heycai-clinic-skills" in out
    assert PIN_SHA in out
    assert REPO in out
    assert "1.0.1" in out
    assert "Install:     hermes plugins install heycai-clinic-skills" in out
    for label in ("Tools:", "Hooks:", "Middleware:", "Env vars:"):
        assert label in out
