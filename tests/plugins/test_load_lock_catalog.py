"""Catalog + pinned-manifest contract tests for the load-lock entry.

The load-lock plugin source is the author's (aron98/load-lock), pinned by
SHA in ``plugin-catalog/load-lock.yaml`` — it is not vendored into this
repo, so no test here imports it. What IS vendored is the pinned
``plugin.yaml`` manifest (``tests/plugins/fixtures/load-lock/plugin.yaml``,
comments-only header, parsed document identical to the pin), which lets
this file run offline and in CI:

* the shipped catalog validator accepts the entry as-is;
* the runtime loader finds exactly one ``load-lock`` (no duplicates);
* every mutated twin of the entry (bad name/sha/tier/category/platform/
  requires_hermes/version/image host/screenshot cap/capability shape...)
  is rejected — a validator that accepted everything would pass the
  positive case vacuously;
* the entry stays in contract with the pinned manifest (tools, hooks,
  requires_env, requires_hermes, version, sha) — the half neither the
  catalog validator nor the manifest parser checks on its own;
* the manifest's config_schema defaults satisfy their own types under
  ``validate_config_schema`` (the loader's warn-never-raise gate).

Refresh the fixture only together with ``plugin-catalog/load-lock.yaml``
(a SHA bump is its own PR — catalog README rule 4); the sha/tool/hook
count assertions below are the tripwire that forces that pairing.
"""

from __future__ import annotations

import copy
import importlib.util
from pathlib import Path

import hermes_yaml
import pytest

from hermes_cli.plugin_catalog import load_catalog, search_catalog
from hermes_cli.plugins_manifest import parse_manifest_file, validate_config_schema

REPO_ROOT = Path(__file__).resolve().parents[2]
ENTRY_PATH = REPO_ROOT / "plugin-catalog" / "load-lock.yaml"
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "load-lock"
PIN_SHA = "d473315d5866f1740f633d8f46e82b2c23c19eec"


@pytest.fixture(scope="module")
def validator():
    """The shipped catalog validator, loaded by path (it is a script)."""
    spec = importlib.util.spec_from_file_location(
        "validate_plugin_catalog", REPO_ROOT / "scripts" / "validate_plugin_catalog.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def entry_data() -> dict:
    return hermes_yaml.safe_load(ENTRY_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def catalog_entries():
    return load_catalog()


@pytest.fixture(scope="module")
def pinned_manifest():
    manifest = parse_manifest_file(
        FIXTURE_DIR / "plugin.yaml", FIXTURE_DIR, "test", "load-lock"
    )
    assert manifest is not None, "pinned plugin.yaml fixture must parse"
    return manifest


# ---------------------------------------------------------------------------
# The entry as-is: validator + loader
# ---------------------------------------------------------------------------


def test_entry_passes_shipped_validator_clean(validator):
    errors, warnings = validator.validate_file(ENTRY_PATH)
    assert errors == []
    assert warnings == []


def test_entry_data_has_no_validation_errors(validator, entry_data):
    errors, _warnings = validator.validate_entry(copy.deepcopy(entry_data))
    assert errors == []


def test_loader_finds_exactly_one_load_lock(catalog_entries):
    names = [e.name for e in catalog_entries]
    assert names.count("load-lock") == 1
    assert len(names) - len(set(names)) == 0  # no duplicates anywhere


def test_loader_search_hits_by_name():
    assert [e.name for e in search_catalog("load-lock")] == ["load-lock"]


# ---------------------------------------------------------------------------
# Mutated twins: each breaks exactly one validator rule and must be rejected
# ---------------------------------------------------------------------------


def _bad_name(d):
    d["name"] = "Load Lock!"


def _bad_sha_short(d):
    d["sha"] = "d473315d"


def _bad_sha_uppercase(d):
    d["sha"] = d["sha"].upper()


def _bad_tier(d):
    d["tier"] = "nightly"


def _bad_category(d):
    d["category"] = "games"


def _bad_platform(d):
    d["platforms"] = ["linux", "plan9"]


def _bad_requires_hermes_clause(d):
    d["requires_hermes"] = "=>0.23.0"


def _bad_requires_hermes_type(d):
    d["requires_hermes"] = 23


def _bad_version_type(d):
    d["version"] = 171


def _bad_repo_scheme(d):
    d["repo"] = "http://github.com/aron98/load-lock"


def _bad_subdir_traversal(d):
    d["subdir"] = "../outside"


def _bad_image_host(d):
    d["image"] = "https://example.com/banner.png"


def _bad_image_scheme(d):
    d["image"] = "http://raw.githubusercontent.com/x.png"


def _too_many_screenshots(d):
    d["screenshots"] = list(d["screenshots"]) * 2  # 4 -> 8, cap is 6


def _bad_screenshot_host(d):
    shots = list(d["screenshots"])
    shots[0] = "https://example.com/shot.png"
    d["screenshots"] = shots


def _bad_capability_shape(d):
    d["capabilities"]["provides_tools"] = "load_lock_acquire"


def _missing_maintainer(d):
    del d["maintainer"]


def _blank_description(d):
    d["description"] = "   "


def _default_on_community_tier(d):
    d["default"] = True


@pytest.mark.parametrize(
    "mutate,token",
    [
        (_bad_name, "name"),
        (_bad_sha_short, "sha"),
        (_bad_sha_uppercase, "sha"),
        (_bad_tier, "tier"),
        (_bad_category, "category"),
        (_bad_platform, "platforms"),
        (_bad_requires_hermes_clause, "requires_hermes"),
        (_bad_requires_hermes_type, "requires_hermes"),
        (_bad_version_type, "version"),
        (_bad_repo_scheme, "repo"),
        (_bad_subdir_traversal, "subdir"),
        (_bad_image_host, "image"),
        (_bad_image_scheme, "image"),
        (_too_many_screenshots, "screenshots"),
        (_bad_screenshot_host, "screenshots"),
        (_bad_capability_shape, "capabilities"),
        (_missing_maintainer, "maintainer"),
        (_blank_description, "description"),
        (_default_on_community_tier, "default"),
    ],
    ids=[
        "name", "sha-short", "sha-uppercase", "tier", "category", "platforms",
        "requires_hermes-clause", "requires_hermes-type", "version-type",
        "repo-scheme", "subdir-traversal", "image-host", "image-scheme",
        "screenshots-cap", "screenshots-host", "capabilities-shape",
        "missing-maintainer", "blank-description", "default-community",
    ],
)
def test_mutated_entry_is_rejected(validator, entry_data, mutate, token):
    mutated = copy.deepcopy(entry_data)
    mutate(mutated)
    errors, _warnings = validator.validate_entry(mutated)
    assert errors, f"mutation ({token}) must be rejected, was accepted"
    assert token in " ".join(errors)


def test_unknown_capability_key_warns_but_does_not_reject(validator, entry_data):
    """Forward compat: unknown capability keys warn, never fail (by design)."""
    mutated = copy.deepcopy(entry_data)
    mutated["capabilities"]["provides_widgets"] = ["load_lock_widget"]
    errors, warnings = validator.validate_entry(mutated)
    assert errors == []
    assert any("provides_widgets" in w for w in warnings)


# ---------------------------------------------------------------------------
# Entry <-> pinned-manifest contract (the half neither validator checks)
# ---------------------------------------------------------------------------


def _env_names(items) -> list[str]:
    """parse_manifest_file yields env entries as strings or dicts."""
    names = []
    for item in items or []:
        names.append(item["name"] if isinstance(item, dict) else str(item))
    return names


def test_entry_matches_pinned_manifest(catalog_entries, pinned_manifest):
    entry = {e.name: e for e in catalog_entries}["load-lock"]

    assert entry.sha == PIN_SHA  # tripwire: fixture refresh must pair with entry
    assert entry.name == pinned_manifest.name == "load-lock"
    assert str(entry.version) == pinned_manifest.version == "1.7.1"

    assert list(entry.capabilities.provides_tools) == list(pinned_manifest.provides_tools)
    assert len(pinned_manifest.provides_tools) == 19
    assert list(entry.capabilities.provides_hooks) == list(pinned_manifest.provides_hooks)
    assert len(pinned_manifest.provides_hooks) == 4

    assert list(entry.capabilities.requires_env) == _env_names(pinned_manifest.requires_env)
    assert entry.requires_hermes == pinned_manifest.requires_hermes


# ---------------------------------------------------------------------------
# Config schema: defaults satisfy their own types; bad settings warn by name
# ---------------------------------------------------------------------------


def test_config_schema_defaults_satisfy_their_types(pinned_manifest):
    schema = pinned_manifest.config_schema
    assert set(schema) == {
        "load_lock_command", "auto_install", "pool",
        "heartbeat", "env_passthrough", "inject_policy",
    }
    defaults = {k: spec["default"] for k, spec in schema.items() if "default" in spec}
    assert validate_config_schema("load-lock", schema, defaults) == []


def test_config_schema_wrong_types_warn_by_key(pinned_manifest):
    warnings = validate_config_schema(
        "load-lock",
        pinned_manifest.config_schema,
        {"auto_install": "yes", "pool": 3, "heartbeat": 1},
    )
    joined = " ".join(warnings)
    for key in ("auto_install", "pool", "heartbeat"):
        assert key in joined


def test_config_schema_bool_does_not_satisfy_int():
    schema = {"count": {"type": "int"}}
    assert validate_config_schema("x", schema, {"count": 1}) == []
    warnings = validate_config_schema("x", schema, {"count": True})
    assert any("count" in w for w in warnings)


def test_config_schema_missing_required_warns():
    schema = {"must_set": {"type": "str", "required": True}}
    warnings = validate_config_schema("x", schema, {})
    assert any("must_set" in w for w in warnings)
    assert validate_config_schema("x", schema, {"must_set": "v"}) == []
