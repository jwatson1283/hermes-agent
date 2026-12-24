"""reading: catalog metadata, schema validation, duplicate handling and discovery.

Covers the entry in `plugin-catalog/reading.yaml` against the structural schema
(`scripts/validate_plugin_catalog.py`) and the runtime catalog parser (`hermes_cli.plugin_catalog`),
guards the catalog-wide uniqueness invariant that makes name lookup unambiguous, and exercises the
discovery surface a user hits (`hermes plugins search` / `hermes plugins info`).

The entry is data-only (plugin-catalog/**); the plugin source is not vendored here. The plugin lives
in the external repo `Nj07r/hermes-reading` and is installed by reference at the pinned sha, so the
capability assertions pin the empty tool/hook/middleware surface the entry declares and the two
Google OAuth env vars it requires. A capabilities or pin bump is a catalog PR and must update
PIN_SHA here.

Unlike a skills-only entry, this one declares env vars: they are names only, resolved at install
time by the operator, so the test pins the exact pair and their order (the catalog's requires_env
list is what `hermes plugins install` reads to decide what to prompt for).

The entry carries no `known_issues` key, so nothing is asserted about it; the pinned-entry CI gate
is what runs the plugin's own review scan at this sha.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import re
import string
from pathlib import Path

import hermes_yaml as yaml
import pytest

from hermes_cli import plugin_catalog as pc

REPO_ROOT = Path(__file__).resolve().parents[2]
CATALOG_DIR = REPO_ROOT / "plugin-catalog"
ENTRY_PATH = CATALOG_DIR / "reading.yaml"
VALIDATOR_PATH = REPO_ROOT / "scripts" / "validate_plugin_catalog.py"

PIN_SHA = "c739110797b0bcd0bad53d8f2a83b8ce1854430d"
REPO = "https://github.com/Nj07r/hermes-reading"

REQUIRED_ENV = ["READING_GOOGLE_CLIENT_ID", "READING_GOOGLE_CLIENT_SECRET"]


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
    matches = [e for e in entries if e.name == "reading"]
    assert len(matches) == 1, "expected exactly one catalog row for reading"
    return matches[0]


def test_entry_parses_the_pinned_metadata(entry):
    assert entry.name == "reading"
    assert entry.title == "Reading"
    assert entry.repo == REPO
    assert entry.sha == PIN_SHA
    assert len(entry.sha) == 40 and all(c in string.hexdigits for c in entry.sha)
    assert entry.version == "1.0.0"
    assert entry.requires_hermes == ">=0.23.1"
    assert entry.maintainer == "Nj07r"
    assert entry.tier == "community"
    assert entry.category == "desktop"
    assert entry.readme is True  # docs render the pinned README unless the entry opts out
    assert entry.platforms == []  # empty = every OS
    assert entry.docs_url == REPO
    assert entry.image == ""
    assert entry.install_identifier == REPO  # no subdir: the repo root is the plugin package


def test_entry_screenshots_are_pinned_to_the_commit(entry):
    """The screenshots are deep-linked to the pinned sha, so a re-pin cannot show stale docs."""
    assert len(entry.screenshots) == 2
    for url in entry.screenshots:
        assert url.startswith("https://raw.githubusercontent.com/Nj07r/hermes-reading/")
        assert PIN_SHA in url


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
    assert entry.name == "reading"
    assert entry.sha == PIN_SHA
    assert entry.version == "1.0.0"
    assert entry.requires_hermes == ">=0.23.1"
    assert entry.tier == "community"
    assert entry.category == "desktop"
    assert entry.readme is True
    assert entry.platforms == []
    assert entry.install_identifier == REPO
    assert entry.capabilities.provides_tools == []
    assert entry.capabilities.provides_hooks == []
    assert entry.capabilities.provides_middleware == []


def test_entry_declares_only_the_google_oauth_env_vars(entry):
    caps = entry.capabilities
    assert caps.provides_tools == []
    assert caps.provides_hooks == []
    assert caps.provides_middleware == []
    assert caps.requires_env == REQUIRED_ENV
    description = entry.description.lower()
    assert "gmail" in description
    assert "desktop" in description
    assert "unsubscribe" in description


def test_entry_is_not_on_the_kill_list(entry):
    assert pc.find_removed(entry.name, CATALOG_DIR) is None
    assert pc.find_removed(entry.repo, CATALOG_DIR) is None


def test_catalog_has_exactly_one_entry_for_this_plugin(entry):
    entries = pc.load_catalog(CATALOG_DIR)
    matches = [e for e in entries if e.name == "reading"]
    assert len(matches) == 1
    assert matches[0].sha == PIN_SHA
    assert matches[0].capabilities.requires_env == REQUIRED_ENV
    lookup = pc.get_catalog_entry("reading", CATALOG_DIR)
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


def test_entry_is_installable_by_catalog_name(entry):
    """`hermes plugins install reading` resolves through this entry: the identifier is the repo itself
    (no subdir), the pin is a full sha, and the version is a real semver."""
    assert entry.install_identifier == entry.repo
    assert len(entry.sha) == 40
    assert re.fullmatch(r"\d+\.\d+\.\d+", entry.version)
    assert entry.docs_url.startswith("https://")


def test_entry_validates_inside_a_catalog_root(tmp_path):
    """The entry is validated as one catalog root, not as an orphan file — the shape the catalog
    loader and CI see when the directory is installed as the catalog."""
    (tmp_path / "reading.yaml").write_text(ENTRY_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    validator = _validator()
    errors: list[str] = []
    warnings: list[str] = []
    for path in validator.collect_paths([str(tmp_path)]):
        file_errors, file_warnings = validator.validate_file(path)
        errors.extend(file_errors)
        warnings.extend(file_warnings)
    assert errors == [], errors
    assert warnings == [], warnings


def test_plugin_search_finds_the_entry_by_name_and_topic():
    entries = pc.load_catalog(CATALOG_DIR)
    by_name = [e.name for e in pc.filter_entries(entries, "reading")]
    assert "reading" in by_name
    by_topic = {e.name for e in pc.filter_entries(entries, "newsletter")}
    assert "reading" in by_topic


def test_plugins_search_json_exposes_the_entry(monkeypatch, capsys):
    from hermes_cli import plugins_cmd_catalog as pcc

    monkeypatch.setattr(pcc, "load_catalog_live", lambda: pc.load_catalog(CATALOG_DIR))
    pcc.cmd_search("reading", json_output=True)
    payload = json.loads(capsys.readouterr().out)
    assert payload["query"] == "reading"
    matches = [r for r in payload["results"] if r["name"] == "reading"]
    assert len(matches) == 1
    result = matches[0]
    assert result["sha"] == PIN_SHA
    assert result["version"] == "1.0.0"
    assert result["capabilities"] == {
        "provides_tools": [],
        "provides_hooks": [],
        "provides_middleware": [],
        "requires_env": REQUIRED_ENV,
    }


def test_plugins_info_resolves_the_pinned_entry(monkeypatch, capsys):
    from hermes_cli import plugins_cmd_catalog as pcc

    monkeypatch.setattr(pc, "load_catalog_live", lambda: pc.load_catalog(CATALOG_DIR))
    monkeypatch.setattr(pcc, "find_removed", lambda *args, **kwargs: None)
    pcc.cmd_info("reading")
    out = capsys.readouterr().out
    assert "reading" in out
    assert PIN_SHA in out
    assert REPO in out
    assert "1.0.0" in out
    assert "Install:     hermes plugins install reading" in out
    for label in ("Tools:", "Hooks:", "Middleware:", "Env vars:"):
        assert label in out
    for name in REQUIRED_ENV:
        assert name in out