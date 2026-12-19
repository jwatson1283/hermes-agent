"""Unreadable plugins must be recorded and surfaced, not silently dropped.

Regression coverage for the skip sites: a manifest that does not parse (YAML or portable JSON),
a directory that cannot be listed at all, and an enabled plugin that never loads because it has no
``register()``. Each is visible in the discovery issue list and, for load failures, in
``PluginManager.failed_loads()``. ``scan_directory``/``collect_directory_manifests`` keep their
old manifest-only return types, so existing callers are unaffected.
"""

from __future__ import annotations

import os
import json

import pytest
import hermes_yaml as yaml

from hermes_cli.plugins import PluginManager
from hermes_cli.plugins_discovery import (
    PluginIssue,
    collect_directory_manifests,
    collect_directory_manifests_with_issues,
    scan_directory,
    scan_directory_with_issues,
)


def _write_plugin(base, name, manifest=None, init="def register(ctx):\n    pass\n"):
    plugin_dir = base / name
    plugin_dir.mkdir(parents=True, exist_ok=True)
    manifest = manifest if manifest is not None else {
        "name": name, "version": "0.1.0", "description": f"test {name}",
    }
    (plugin_dir / "plugin.yaml").write_text(yaml.safe_dump(manifest))
    (plugin_dir / "__init__.py").write_text(init)
    return plugin_dir


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    home = tmp_path / "hermes_home"
    (home / "plugins").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(tmp_path / "empty-bundled"))
    (tmp_path / "empty-bundled").mkdir()
    return home


def _plugins(home):
    return home / "plugins"


class TestScanDirectoryIssues:
    def test_broken_yaml_is_a_parse_error_with_the_manifest_file(self, tmp_path):
        plugins = tmp_path / "plugins"
        plugins.mkdir()
        _write_plugin(plugins, "zz-ok")
        (plugins / "zz-bad-yaml").mkdir()
        (plugins / "zz-bad-yaml" / "plugin.yaml").write_text(
            "name: zz-bad-yaml\nversion: [unclosed\nkind: standalone\n")

        manifests, issues = scan_directory_with_issues(plugins, "user")

        assert [m.name for m in manifests] == ["zz-ok"]
        assert len(issues) == 1
        issue = issues[0]
        assert issue.kind == "parse_error"
        assert issue.source == "user"
        assert issue.path == str(plugins / "zz-bad-yaml")
        assert issue.manifest_file == str(plugins / "zz-bad-yaml" / "plugin.yaml")
        assert "while parsing" in (issue.error or "")
        assert str(issue).startswith(issue.path)

    def test_broken_portable_json_is_a_parse_error(self, tmp_path):
        plugins = tmp_path / "plugins"
        plugins.mkdir()
        (plugins / "zz-bad-portable").mkdir()
        (plugins / "zz-bad-portable" / "plugin.json").write_text("{not json")

        manifests, issues = scan_directory_with_issues(plugins, "user")

        assert manifests == []
        assert len(issues) == 1
        assert issues[0].kind == "parse_error"
        assert issues[0].manifest_file is not None
        assert issues[0].manifest_file.endswith("plugin.json")
        assert "not valid readable JSON" in (issues[0].error or "")

    def test_unreadable_directory_is_a_read_error(self, tmp_path):
        if os.geteuid() == 0:  # root can still read a mode-000 dir, so the case cannot be built
            pytest.skip("running as root")
        plugins = tmp_path / "plugins"
        plugins.mkdir()
        _write_plugin(plugins, "zz-ok")
        locked = plugins / "zz-locked"
        locked.mkdir()
        (locked / "plugin.yaml").write_text(yaml.safe_dump({"name": "zz-locked", "version": "1.0.0"}))
        locked.chmod(0)

        try:
            manifests, issues = scan_directory_with_issues(plugins, "user")
        finally:
            locked.chmod(0o755)

        assert [m.name for m in manifests] == ["zz-ok"]
        assert len(issues) == 1
        assert issues[0].kind == "read_error"
        assert issues[0].path == str(locked)

    def test_nested_category_issue_does_not_swallow_sibling_manifests(self, tmp_path):
        plugins = tmp_path / "plugins"
        plugins.mkdir()
        (plugins / "web" / "zz-bad").mkdir(parents=True)
        (plugins / "web" / "zz-bad" / "plugin.yaml").write_text("name: zz-bad\nversion: [unclosed\n")
        _write_plugin(plugins, "zz-ok")

        manifests, issues = scan_directory_with_issues(plugins, "user")

        assert "zz-ok" in [m.name for m in manifests]
        assert [i.path for i in issues] == [str(plugins / "web" / "zz-bad")]

    def test_legacy_scan_directory_still_returns_manifests_only(self, tmp_path):
        plugins = tmp_path / "plugins"
        plugins.mkdir()
        _write_plugin(plugins, "zz-ok")
        (plugins / "zz-bad-yaml").mkdir()
        (plugins / "zz-bad-yaml" / "plugin.yaml").write_text("name: zz-bad\nversion: [unclosed\n")

        legacy = scan_directory(plugins, "user")
        manifests, issues = scan_directory_with_issues(plugins, "user")

        assert isinstance(legacy, list)
        assert legacy == manifests
        assert [i.path for i in issues] == [str(plugins / "zz-bad-yaml")]

    def test_collect_directory_manifests_keeps_the_old_return_type(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        plugins = home / "plugins"
        plugins.mkdir(parents=True)
        _write_plugin(plugins, "zz-ok")
        (plugins / "zz-bad-yaml").mkdir()
        (plugins / "zz-bad-yaml" / "plugin.yaml").write_text("name: zz-bad\nversion: [unclosed\n")
        monkeypatch.setenv("HERMES_HOME", str(home))

        legacy = collect_directory_manifests()
        manifests, issues = collect_directory_manifests_with_issues()

        assert isinstance(legacy, list)
        assert legacy == manifests
        assert [i.path for i in issues] == [str(plugins / "zz-bad-yaml")]
        assert all(isinstance(i, PluginIssue) for i in issues)


class TestManagerSurfacesFailures:
    def test_unreadable_manifest_is_recorded_and_not_loaded(self, hermes_home):
        _write_plugin(_plugins(hermes_home), "zz-ok")
        (_plugins(hermes_home) / "zz-bad-yaml").mkdir()
        (_plugins(hermes_home) / "zz-bad-yaml" / "plugin.yaml").write_text(
            "name: zz-bad-yaml\nversion: [unclosed\n")
        (_plugins(hermes_home) / "zz-bad-portable").mkdir()
        (_plugins(hermes_home) / "zz-bad-portable" / "plugin.json").write_text("{not json")
        (hermes_home / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": ["zz-ok"]}}))

        mgr = PluginManager()
        mgr.discover_and_load()

        assert {i.path for i in mgr.discovery_issues()} == {
            str(_plugins(hermes_home) / "zz-bad-yaml"),
            str(_plugins(hermes_home) / "zz-bad-portable"),
        }
        assert all(i.kind == "parse_error" for i in mgr.discovery_issues())
        # The good plugin next to them still loads.
        assert "zz-ok" in mgr._plugins

    def test_missing_register_is_a_load_failure(self, hermes_home):
        _write_plugin(_plugins(hermes_home), "zz-no-register", init="# no register function\n")
        _write_plugin(_plugins(hermes_home), "zz-ok")
        (hermes_home / "config.yaml").write_text(
            yaml.safe_dump({"plugins": {"enabled": ["zz-no-register", "zz-ok"]}}))

        mgr = PluginManager()
        mgr.discover_and_load()

        failed = {p.manifest.name: p for p in mgr.failed_loads()}
        assert "zz-no-register" in failed
        assert failed["zz-no-register"].load_failed is True
        assert failed["zz-no-register"].error == "no register() function"
        # The plugin that does load is not reported as a failure.
        assert "zz-ok" not in failed

    def test_version_gate_is_not_a_failure(self, hermes_home):
        _write_plugin(
            _plugins(hermes_home), "zz-too-new",
            manifest={"name": "zz-too-new", "version": "1.0.0", "requires_hermes": "999.0.0"},
        )
        (hermes_home / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": ["zz-too-new"]}}))

        mgr = PluginManager()
        mgr.discover_and_load()

        # A version gate is a deliberate skip, not a broken plugin: it must not be reported as a
        # load failure and must not be a discovery issue either.
        assert "zz-too-new" not in {p.manifest.name for p in mgr.failed_loads()}
        assert mgr.discovery_issues() == []

    def test_plugin_discovery_issues_nowait_matches_manager(self, hermes_home):
        _write_plugin(_plugins(hermes_home), "zz-ok")
        (_plugins(hermes_home) / "zz-bad-yaml").mkdir()
        (_plugins(hermes_home) / "zz-bad-yaml" / "plugin.yaml").write_text("name: zz-bad\nversion: [unclosed\n")
        (hermes_home / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": ["zz-ok"]}}))

        from hermes_cli.plugins import get_plugin_manager, plugin_discovery_issues_nowait

        get_plugin_manager().discover_and_load()
        issues = plugin_discovery_issues_nowait()

        assert issues is not None
        assert [i.path for i in issues] == [str(_plugins(hermes_home) / "zz-bad-yaml")]
        assert all(isinstance(i, PluginIssue) for i in issues)