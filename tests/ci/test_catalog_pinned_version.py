"""The plugin-catalog pinned-source gate's entry-``version`` check (README rule 14).

Mutation-proven gap (PR #165040 review): an entry labelled ``version: "1.28.0"``
pinned at the 1.30.0 commit passed both catalog gates, because neither compared
the label with the pinned package's own declared version. These cases pin the
policy for every combination:

* both sides declare a version -> they must agree (exact, or PEP 440-equal);
* the entry omits ``version`` -> warn, never fail (the field is optional);
* the package declares no version -> warn, never fail (manifest versions are
  optional too, so an unverifiable label cannot block a pin bump);
* neither declares one -> silent pass.

The native manifest wins when both kinds exist (``plugin.yaml`` over
``plugin.json``), exactly as the gate's manifest check reads it.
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


def _plugin_dir(tmp_path, files):
    plugin = tmp_path / "plugin"
    plugin.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (plugin / name).write_text(content, encoding="utf-8")
    return str(plugin)


# ── both sides declare: mismatch rejects, agreement passes ────────────────────

def test_the_mutation_entry_1280_at_the_1300_pin_is_rejected(tmp_path):
    # The PR #165040 mutation: adaptlypost's pin declares 1.30.0 in plugin.json
    # while the entry claims 1.28.0. Both gates used to stay green on this.
    plugin_dir = _plugin_dir(tmp_path, {"plugin.json": json.dumps(
        {"name": "fixture", "version": "1.30.0"})})
    with pytest.raises(gate.EntryRejected, match=r"entry version '1\.28\.0' does not match"):
        gate._check_version("entry.yaml", "1.28.0", plugin_dir)


def test_a_truthful_entry_version_passes(tmp_path):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.json": json.dumps(
        {"name": "fixture", "version": "1.30.0"})})
    gate._check_version("entry.yaml", "1.30.0", plugin_dir)  # no raise


@pytest.mark.parametrize("entry_version, package_version", [
    ("1.4", "1.4.0"),          # PEP 440 zero-padding: same release
    ("v1.4.0", "1.4.0"),       # a leading v is packaging's spelling, not a new version
    ("2024.01", "2024.1"),
])
def test_pep440_equal_labels_pass(tmp_path, entry_version, package_version):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": f"name: fixture\nversion: \"{package_version}\"\n"})
    gate._check_version("entry.yaml", entry_version, plugin_dir)


@pytest.mark.parametrize("entry_version, package_version", [
    ("1.30.0", "1.30.0+build.7"),  # a local segment is a different build, not the same release
    ("latest", "1.30.0"),
    ("beta", "latest"),            # non-PEP 440 labels must still match exactly
])
def test_disagreeing_labels_are_rejected(tmp_path, entry_version, package_version):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": f"name: fixture\nversion: \"{package_version}\"\n"})
    with pytest.raises(gate.EntryRejected, match="does not match"):
        gate._check_version("entry.yaml", entry_version, plugin_dir)


def test_an_identical_non_pep440_label_passes(tmp_path):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": "name: fixture\nversion: \"latest\"\n"})
    gate._check_version("entry.yaml", "latest", plugin_dir)


def test_a_yaml_numeric_package_version_is_read_as_the_runtime_reads_it(tmp_path):
    # Unquoted `version: 1.30` is the float 1.3 to YAML, and the runtime's
    # manifest parser stringifies it to "1.3" — the gate compares against that.
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": "name: fixture\nversion: 1.30\n"})
    assert gate.pinned_package_version(plugin_dir) == "1.3"
    gate._check_version("entry.yaml", "1.3", plugin_dir)


def test_the_native_manifest_wins_over_plugin_json(tmp_path):
    # Both manifests exist: the runtime loads plugin.yaml, so its (absent)
    # version is the package's — the plugin.json 9.9.9 must not decide this.
    plugin_dir = _plugin_dir(tmp_path, {
        "plugin.yaml": "name: fixture\n",
        "plugin.json": json.dumps({"name": "fixture", "version": "9.9.9"}),
    })
    assert gate.pinned_package_version(plugin_dir) == ""
    gate._check_version("entry.yaml", "1.0.0", plugin_dir)  # warns, never raises


# ── one side silent: warn, never fail ─────────────────────────────────────────

def test_an_entry_without_a_version_warns_instead_of_failing(tmp_path, capsys):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.json": json.dumps(
        {"name": "fixture", "version": "1.30.0"})})
    gate._check_version("entry.yaml", "", plugin_dir)
    out = capsys.readouterr().out
    assert "::warning" in out and "1.30.0" in out


def test_a_package_without_a_version_warns_instead_of_failing(tmp_path, capsys):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": "name: fixture\n"})
    gate._check_version("entry.yaml", "1.30.0", plugin_dir)
    out = capsys.readouterr().out
    assert "::warning" in out and "declares no version" in out


def test_neither_side_declaring_a_version_is_a_silent_pass(tmp_path, capsys):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.yaml": "name: fixture\n"})
    gate._check_version("entry.yaml", "", plugin_dir)
    assert "::warning" not in capsys.readouterr().out


def test_a_package_declaring_no_version_in_plugin_json_warns(tmp_path, capsys):
    plugin_dir = _plugin_dir(tmp_path, {"plugin.json": json.dumps({"name": "fixture"})})
    gate._check_version("entry.yaml", "1.0.0", plugin_dir)
    assert "declares no version" in capsys.readouterr().out


# ── the isolated field reader carries VERSION, refused before it is echoed ──

@pytest.mark.parametrize("entry, version, bad", [
    ({"repo": "https://x/y", "sha": "a" * 40, "version": "1.30.0"}, "1.30.0", ""),
    ({"repo": "https://x/y", "sha": "a" * 40}, "", ""),
    ({"repo": "https://x/y", "sha": "a" * 40, "version": None}, "", ""),
    ({"repo": "https://x/y", "sha": "a" * 40, "version": 1.28}, "", "version must be a string"),
    ({"repo": "https://x/y", "sha": "a" * 40, "version": "1.28.0\n::error::x"},
     "", "version must be 1-32 chars"),
    ({"repo": "https://x/y", "sha": "a" * 40, "version": ""}, "", "version must be 1-32 chars"),
    ({"repo": "https://x/y", "sha": "a" * 40, "version": "x" * 33}, "", "version must be 1-32 chars"),
])
def test_entry_version_field_reading(entry, version, bad):
    read = fields.source_fields(entry)
    assert read["VERSION"] == version
    assert read["BAD"].startswith(bad) if bad else read["BAD"] == ""


# ── end to end through validate_entry (Linux-only like its CI job) ───────────

def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def pinned_json(tmp_path, monkeypatch):
    """A pinned portable package declaring 1.30.0, served at REPO_URL."""
    origin = tmp_path / "origin"
    (origin / "plugin").mkdir(parents=True)
    (origin / "plugin" / "plugin.json").write_text(
        json.dumps({"name": "fixture", "version": "1.30.0"}), encoding="utf-8")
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


def _entry(tmp_path, sha, version):
    entry = tmp_path / "entry.yaml"
    version_line = f'version: "{version}"\n' if version else ""
    entry.write_text(f"repo: {REPO_URL}\nsha: {sha}\nsubdir: plugin\n{version_line}"
                     f"requires_hermes: \"<0.23.5\"\n", encoding="utf-8")
    return str(entry)


@pytest.mark.platforms("linux")
def test_validate_entry_rejects_the_version_mutation_before_validating(tmp_path, pinned_json):
    sha, calls = pinned_json
    with pytest.raises(gate.EntryRejected, match=r"entry version '1\.28\.0' does not match"):
        gate.validate_entry(_entry(tmp_path, sha, "1.28.0"), str(tmp_path / "work"),
                            core_version="0.23.5")
    assert not calls.exists()  # rejected on the label, before any pinned code ran


@pytest.mark.platforms("linux")
def test_validate_entry_accepts_a_truthful_version(tmp_path, pinned_json):
    sha, calls = pinned_json
    skipped = gate.validate_entry(_entry(tmp_path, sha, "1.30.0"), str(tmp_path / "work"),
                                  core_version="0.23.5")
    assert skipped  # capped below this core: the probe may fail, the label may not lie
    assert calls.exists()
