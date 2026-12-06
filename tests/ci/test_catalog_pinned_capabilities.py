"""The plugin-catalog pinned-source gate's entry-``capabilities`` check (README rule 6).

Mutation-proven gap (upstream #165072): an entry on ``hermes-proton.yaml`` with
one tool removed from ``capabilities.provides_tools`` (36 of 37) passed both
catalog gates, because neither compared the entry's capabilities block with the
pinned manifest's own declaration. These cases pin the policy:

* native manifest (``plugin.yaml``/``plugin.yml``): the entry's
  ``provides_tools`` / ``provides_hooks`` / ``provides_middleware`` must equal
  the manifest's sets (``hooks:`` is the manifest's alias for hooks) — an
  understated or overstated block rejects, on files alone, before the plugin
  is imported and even when ``requires_hermes`` excludes this core;
* portable manifest (``plugin.json``): the schema carries no ``provides_*``
  fields to compare with, so a non-empty entry block warns as unverifiable
  instead of failing (the same warn posture as an undeclared version);
* the isolated field reader carries the three lists and refuses malformed
  ones before anything echoes them.

The hermes-proton shape is the fixture shape: 37 tools, one hook, no
middleware, at both pins (measured against the codeload tarballs, which agree
with the GitHub contents API).
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "ci"))

import catalog_entry_fields as fields
import catalog_validate_pinned_entries as gate

ROOT = Path(__file__).resolve().parents[2]
REPO_URL = "https://fixture.invalid/repo"
TOOLS = [f"fixture_tool_{i:02d}" for i in range(37)]


def _plugin_dir(tmp_path, files):
    plugin = tmp_path / "plugin"
    plugin.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (plugin / name).write_text(content, encoding="utf-8")
    return str(plugin)


def _manifest_yaml(tools=None, hooks=None, middleware=None, hooks_key="provides_hooks"):
    lines = ["name: fixture", 'version: "1.0.0"']
    if tools is not None:
        lines.append("provides_tools:")
        lines += [f"  - {tool}" for tool in tools]
    if hooks is not None:
        lines.append(f"{hooks_key}:")
        lines += [f"  - {hook}" for hook in hooks]
    if middleware is not None:
        lines.append("provides_middleware:")
        lines += [f"  - {item}" for item in middleware]
    return "\n".join(lines) + "\n"


def _entry_dict(tools=None, hooks=None, middleware=None, capabilities=True):
    entry = {"repo": "https://x/y", "sha": "a" * 40}
    if capabilities:
        caps = {}
        if tools is not None:
            caps["provides_tools"] = tools
        if hooks is not None:
            caps["provides_hooks"] = hooks
        if middleware is not None:
            caps["provides_middleware"] = middleware
        entry["capabilities"] = caps
    return entry


def _check(entry: dict, plugin_dir: str) -> None:
    read = fields.source_fields(entry)
    assert read["BAD"] == "", read["BAD"]
    gate._check_capabilities(
        "entry.yaml",
        list(filter(None, read["CAP_TOOLS"].split("\n"))),
        list(filter(None, read["CAP_HOOKS"].split("\n"))),
        list(filter(None, read["CAP_MIDDLEWARE"].split("\n"))),
        plugin_dir,
    )


# ── the #165072 mutants: understated / overstated blocks reject ──────────────

def test_one_tool_removed_from_provides_tools_is_rejected(tmp_path):
    # The issue's mutant: 36 of the manifest's 37 tools in the entry.
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": _manifest_yaml(TOOLS, ["pre_tool_call"])})
    with pytest.raises(gate.EntryRejected, match=r"provides_tools.*only in the pinned manifest.*fixture_tool_36"):
        _check(_entry_dict(TOOLS[:-1], ["pre_tool_call"], []), plugin_dir)


def test_a_tool_the_manifest_never_declares_is_rejected(tmp_path):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": _manifest_yaml(TOOLS, ["pre_tool_call"])})
    with pytest.raises(gate.EntryRejected, match=r"provides_tools.*only in the entry.*sneaky_tool"):
        _check(_entry_dict([*TOOLS, "sneaky_tool"], ["pre_tool_call"], []), plugin_dir)


def test_a_missing_hook_is_rejected(tmp_path):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": _manifest_yaml([], ["pre_tool_call", "post_tool_call"])})
    with pytest.raises(gate.EntryRejected, match=r"provides_hooks"):
        _check(_entry_dict([], ["pre_tool_call"], []), plugin_dir)


def test_undeclared_middleware_is_rejected(tmp_path):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": _manifest_yaml([], [], [])})
    with pytest.raises(gate.EntryRejected, match=r"provides_middleware"):
        _check(_entry_dict([], [], ["some_middleware"]), plugin_dir)


def test_an_entry_with_no_capabilities_block_is_rejected_when_the_manifest_declares(tmp_path):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": _manifest_yaml(TOOLS, ["pre_tool_call"])})
    with pytest.raises(gate.EntryRejected, match=r"provides_tools"):
        _check(_entry_dict(capabilities=False), plugin_dir)


def test_a_malformed_manifest_declaration_fails_closed(tmp_path):
    # provides_tools as a bare string is not a declaration the runtime reads.
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": "name: fixture\nprovides_tools: fixture_tool_00\n"})
    with pytest.raises(gate.EntryRejected, match=r"provides_tools is not a list"):
        _check(_entry_dict(TOOLS, [], []), plugin_dir)


# ── truthful blocks pass, order aside ────────────────────────────────────────

def test_the_truthful_block_passes(tmp_path):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": _manifest_yaml(TOOLS, ["pre_tool_call"], [])})
    _check(_entry_dict(TOOLS, ["pre_tool_call"], []), plugin_dir)  # no raise


def test_declaration_order_does_not_matter(tmp_path):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": _manifest_yaml(list(reversed(TOOLS)), ["pre_tool_call"])})
    _check(_entry_dict(TOOLS, ["pre_tool_call"], []), plugin_dir)  # no raise


def test_the_bundled_hooks_alias_matches(tmp_path):
    # Manifests that spell it `hooks:` declare the same thing (plugins_manifest).
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": _manifest_yaml([], ["pre_tool_call"], hooks_key="hooks")})
    _check(_entry_dict([], ["pre_tool_call"], []), plugin_dir)  # no raise


def test_both_sides_declaring_nothing_passes(tmp_path):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": "name: fixture\n"})
    _check(_entry_dict([], [], []), plugin_dir)  # no raise


# ── portable packages: unverifiable block warns (plugin.json has no provides_*) ─

def test_a_portable_entry_with_a_block_warns_instead_of_failing(tmp_path, capsys):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.json": json.dumps({"name": "fixture", "version": "1.0.0"})})
    _check(_entry_dict(["some_tool"], [], []), plugin_dir)
    out = capsys.readouterr().out
    assert "::warning" in out and "cannot be checked" in out


def test_a_portable_entry_with_an_empty_block_is_a_silent_pass(tmp_path, capsys):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.json": json.dumps({"name": "fixture", "version": "1.0.0"})})
    _check(_entry_dict([], [], []), plugin_dir)
    assert "::warning" not in capsys.readouterr().out


# ── the isolated field reader carries the block, refused before it is echoed ──

_WS_BAD = "capabilities.provides_tools entries must be plain names without whitespace"
@pytest.mark.parametrize("caps, tools, bad", [
    ({"provides_tools": ["a", "b"]}, "a\nb", ""),
    ({}, "", ""),
    ({"provides_hooks": ["pre_tool_call"]}, "", ""),
    ({"provides_tools": "a"}, "", "capabilities.provides_tools must be a list of strings"),
    ({"provides_tools": [1]}, "", "capabilities.provides_tools must be a list of strings"),
    ({"provides_tools": ["a b"]}, "", _WS_BAD),
    ({"provides_tools": ["a\nb"]}, "", _WS_BAD),
    ({"provides_tools": [""]}, "", _WS_BAD),
    ({"provides_middleware": None}, "", "capabilities.provides_middleware must be a list of strings"),
])
def test_capabilities_field_reading(caps, tools, bad):
    entry = {"repo": "https://x/y", "sha": "a" * 40, "capabilities": caps}
    read = fields.source_fields(entry)
    if bad:
        assert read["BAD"].startswith(bad), read["BAD"]
    else:
        assert read["BAD"] == ""
        assert read["CAP_TOOLS"] == tools


def test_a_non_mapping_capabilities_block_is_rejected():
    read = fields.source_fields({"repo": "https://x/y", "sha": "a" * 40, "capabilities": ["x"]})
    assert read["BAD"].startswith("capabilities must be a mapping")


def test_the_field_reader_and_the_gate_agree_on_the_key_set():
    # _read_fields() requires exact key-set equality, so the two files must move
    # together (#165072): every emitted key is in the gate's allowlist and back.
    read = fields.source_fields({"repo": "https://x/y", "sha": "a" * 40})
    assert set(read) == set(gate._FIELDS)


# ── pyproject fallback for the version check (manifest silent) ───────────────

def test_pyproject_version_decides_when_the_manifest_declares_none(tmp_path):
    plugin_dir = _plugin_dir(tmp_path, {
        "plugin.yaml": "name: fixture\n",
        "pyproject.toml": '[project]\nname = "fixture"\nversion = "1.30.0"\n',
    })
    assert gate.pinned_package_version(plugin_dir) == "1.30.0"
    with pytest.raises(gate.EntryRejected, match=r"entry version '1\.28\.0' does not match"):
        gate._check_version("entry.yaml", "1.28.0", plugin_dir)


def test_the_manifest_version_wins_over_pyproject(tmp_path):
    plugin_dir = _plugin_dir(tmp_path, {
        "plugin.yaml": 'name: fixture\nversion: "2.0.0"\n',
        "pyproject.toml": '[project]\nname = "fixture"\nversion = "1.30.0"\n',
    })
    assert gate.pinned_package_version(plugin_dir) == "2.0.0"
    gate._check_version("entry.yaml", "2.0.0", plugin_dir)  # no raise


def test_a_versionless_pyproject_leaves_the_label_unverifiable(tmp_path, capsys):
    plugin_dir = _plugin_dir(tmp_path, {
        "plugin.yaml": "name: fixture\n",
        "pyproject.toml": '[project]\nname = "fixture"\ndynamic = ["version"]\n',
    })
    assert gate.pinned_package_version(plugin_dir) == ""
    gate._check_version("entry.yaml", "1.30.0", plugin_dir)  # warns, never raises
    assert "declares no version" in capsys.readouterr().out


# ── end to end through validate_entry (Linux-only like its CI job) ───────────

def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def pinned_native(tmp_path, monkeypatch):
    """A pinned native package declaring 37 tools, served at REPO_URL."""
    origin = tmp_path / "origin"
    (origin / "plugin").mkdir(parents=True)
    (origin / "plugin" / "plugin.yaml").write_text(
        _manifest_yaml(TOOLS, ["pre_tool_call"], []), encoding="utf-8")
    _git(origin, "init", "-q")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "x")
    sha = _git(origin, "rev-parse", "HEAD")
    calls = tmp_path / "hermes.calls"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    report = json.dumps({"ok": True, "warnings": [], "isolation": None,
                         "checks": [{"name": "manifest", "ok": True, "detail": "d"}]}, indent=2)
    (tmp_path / "report.json").write_text(report, encoding="utf-8")
    stub = bin_dir / "hermes"
    stub.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\ncat "{tmp_path / "report.json"}"\nexit 0\n',
                    encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{Path(sys.executable).parent}:{os.environ['PATH']}")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(ROOT))
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", REPO_URL)
    (tmp_path / "work").mkdir()
    return sha, calls


def _entry(tmp_path, sha, tools):
    entry = tmp_path / "entry.yaml"
    lines = [f"repo: {REPO_URL}", f"sha: {sha}", "subdir: plugin", 'version: "1.0.0"',
             'requires_hermes: "<0.23.5"', "capabilities:", "  provides_tools:"]
    lines += [f"    - {tool}" for tool in tools]
    lines += ["  provides_hooks:", "    - pre_tool_call", "  provides_middleware: []"]
    entry.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(entry)


@pytest.mark.platforms("linux")
def test_validate_entry_rejects_the_36_of_37_mutation_before_validating(tmp_path, pinned_native):
    sha, calls = pinned_native
    with pytest.raises(gate.EntryRejected, match=r"provides_tools"):
        gate.validate_entry(_entry(tmp_path, sha, TOOLS[:-1]), str(tmp_path / "work"),
                            core_version="0.23.5")
    assert not calls.exists()  # rejected on files, before the probe could be skipped or run


@pytest.mark.platforms("linux")
def test_validate_entry_accepts_the_truthful_block(tmp_path, pinned_native):
    sha, calls = pinned_native
    skipped = gate.validate_entry(_entry(tmp_path, sha, TOOLS), str(tmp_path / "work"),
                                  core_version="0.23.5")
    assert skipped  # capped below this core: the probe may fail, the block may not lie
    assert calls.exists()
