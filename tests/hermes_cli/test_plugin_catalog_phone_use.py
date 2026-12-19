"""hermes-phone-use: catalog parsing, schema validation and duplicate prevention.

Covers the entry in `plugin-catalog/hermes-phone-use.yaml` against the structural schema
(`scripts/validate_plugin_catalog.py`) and the runtime catalog parser (`hermes_cli.plugin_catalog`),
and guards the catalog-wide uniqueness invariant: no two entries share a plugin name, so
`get_catalog_entry()` is unambiguous.

The duplicate check is a guard on the real catalog (3163 entries, all validated). The structural
validator and runtime parser do not reject duplicates today, so a future dedupe/validation change
should extend the entry path — this test pins the invariant the catalog depends on.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import hermes_yaml as yaml
from hermes_cli import plugin_catalog as pc

REPO_ROOT = Path(__file__).resolve().parents[2]
CATALOG_DIR = REPO_ROOT / "plugin-catalog"
ENTRY = CATALOG_DIR / "hermes-phone-use.yaml"
PIN_SHA = "a2fc998c4a23351d8659654d8db3338a05a8b349"

TOOLS = [
    "phone_apps",
    "phone_batch",
    "phone_connect",
    "phone_files",
    "phone_handoff",
    "phone_key",
    "phone_launch",
    "phone_observe",
    "phone_release",
    "phone_request_approval",
    "phone_swipe",
    "phone_tap",
    "phone_type",
    "phone_wait_for",
]


def _entry() -> dict:
    return yaml.safe_load(ENTRY.read_text(encoding="utf-8"))


def _validator():
    """Load scripts/validate_plugin_catalog.py as a module (it is a script, not a package)."""
    spec = importlib.util.spec_from_file_location(
        "validate_plugin_catalog_under_test",
        REPO_ROOT / "scripts/validate_plugin_catalog.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_entry_parses_the_pinned_fields():
    entry = _entry()
    assert entry["name"] == "hermes-phone-use"
    assert entry["title"] == "Hermes Phone Use"
    assert entry["repo"] == "https://github.com/brucexu-eth/hermes-phone-use"
    assert entry["sha"] == PIN_SHA
    assert entry["version"] == "0.2.0"
    assert entry["requires_hermes"] == ">=0.22.7"
    assert entry["maintainer"] == "brucexu-eth"
    assert entry["tier"] == "community"
    assert entry["category"] == "tools"

    caps = entry["capabilities"]
    assert caps["provides_tools"] == TOOLS
    assert caps["provides_hooks"] == []
    assert caps["provides_middleware"] == []
    assert caps["requires_env"] == ["PINKY_TOKEN"]


def test_entry_has_no_unknown_top_level_keys():
    errors, warnings = _validator().validate_entry(_entry())
    assert errors == []
    assert warnings == []


def test_entry_passes_the_structural_validator():
    """Run the real CLI entry point in-process (no subprocess: the repo's home-I/O guard
    trips on its own CLI-launcher introspection for every subprocess in this environment)."""
    import contextlib
    import importlib.util
    import io

    spec = importlib.util.spec_from_file_location(
        "validate_plugin_catalog_under_test",
        REPO_ROOT / "scripts/validate_plugin_catalog.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        rc = module.main([str(ENTRY)])
    output = stdout.getvalue()
    assert rc == 0, output
    assert "OK: 1 file(s) valid" in output


def test_entry_loads_through_the_runtime_parser():
    entry = pc.entry_from_mapping(_entry(), "catalog-entry")
    assert entry is not None
    assert entry.name == "hermes-phone-use"
    assert entry.sha == PIN_SHA
    assert entry.version == "0.2.0"
    assert entry.requires_hermes == ">=0.22.7"
    assert entry.tier == "community"
    assert entry.category == "tools"
    assert list(entry.capabilities.provides_tools) == TOOLS
    assert entry.capabilities.provides_hooks == []
    assert entry.capabilities.provides_middleware == []
    assert entry.capabilities.requires_env == ["PINKY_TOKEN"]


def test_catalog_has_exactly_one_entry_for_this_plugin():
    entries = pc.load_catalog(CATALOG_DIR)
    matches = [e for e in entries if e.name == "hermes-phone-use"]
    assert len(matches) == 1
    assert matches[0].sha == PIN_SHA
    assert list(matches[0].capabilities.provides_tools) == TOOLS


def test_catalog_names_are_unique():
    """get_catalog_entry() returns the first match, so duplicate names would be ambiguous."""
    entries = pc.load_catalog(CATALOG_DIR)
    names = [entry.name for entry in entries]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == [], f"duplicate catalog entries: {duplicates}"


def test_get_catalog_entry_returns_the_pinned_entry():
    entry = pc.get_catalog_entry("hermes-phone-use", CATALOG_DIR)
    assert entry is not None
    assert entry.sha == PIN_SHA
    assert entry.capabilities.provides_tools == TOOLS
