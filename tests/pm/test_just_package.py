"""just is a developer tool: the test-environment install provisions it, a user install never does."""

from __future__ import annotations

import argparse
import ast
import importlib
import json
import re
import tomllib
from pathlib import Path

import pytest

import pm.cli
from pm.lock import Lockfile
from pm.paths import lockfile_path
from pm.registry import get_package, source_install_packages

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def requested(monkeypatch):
    names: list[str] = []

    def fake_install_names(batch, target=None, *, verify=True):
        names.extend(batch)
        return 0

    monkeypatch.setattr(pm.cli, "_install_names", fake_install_names)
    monkeypatch.setattr(pm.cli, "_install_python_environments", lambda *args, **kwargs: 0)
    monkeypatch.setattr(importlib.import_module("pm.install"), "activate", lambda **kwargs: [])
    monkeypatch.setattr(importlib.import_module("pm.environments"), "record_activation_inputs",
                        lambda *args, **kwargs: None)
    return names


@pytest.mark.parametrize("test_environment,provisioned", [(None, False), ("", True)])
def test_only_the_test_environment_install_requests_just(requested, test_environment, provisioned):
    lockfile = Lockfile(lockfile_path())
    assert "just" in lockfile.names()
    assert "just" not in source_install_packages(lockfile.names())
    args = argparse.Namespace(names=None, tools_only=False, test_environment=test_environment)
    assert pm.cli.cmd_install(args) == 0
    assert ("just" in requested) is provisioned


def test_a_lockfile_without_just_still_installs_without_it(requested, tmp_path, monkeypatch):
    lock_path = tmp_path / "lock.json"
    lock_path.write_text(json.dumps({"schema": 1, "packages": {
        name: Lockfile(lockfile_path())._packages[name] for name in ("python", "uv")}}), encoding="utf-8")
    monkeypatch.setattr(importlib.import_module("pm.install"), "_lockfile", lambda: Lockfile(lock_path))
    monkeypatch.setattr(pm.cli, "_lockfile", lambda: Lockfile(lock_path))
    args = argparse.Namespace(names=None, tools_only=False, test_environment="")
    assert pm.cli.cmd_install(args) == 0
    assert "just" not in requested


def test_every_locked_just_artifact_is_the_url_fetch_url_builds():
    lockfile = Lockfile(lockfile_path())
    package = get_package("just")
    version = lockfile.version("just")
    assert version
    locked = {target: [row["url"] for row in lockfile.artifacts("just", target)]
              for target in lockfile.pinned_artifacts("just")}
    assert locked
    for target, urls in locked.items():
        assert urls == package.fetch_urls(version, target), target


def test_a_desktop_bundle_never_stages_just():
    from scripts.bundles import native

    assert "just" in Lockfile(lockfile_path()).names()
    assert "just" not in native._bundle_package_names()


def _fake_binary(tmp_path, name: str = "just"):
    """A file whose header no architecture check can read, and that exits 1 when run."""
    entry = tmp_path / "entry"
    entry.mkdir()
    binary = entry / name
    binary.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    binary.chmod(0o755)
    return entry


def test_termux_just_is_checked_by_file_evidence_and_never_run(tmp_path, monkeypatch):
    # On Termux the static musl just is checked from its file only; running it is
    # left to the device. The probe would fail (the fake exits 1) if it ran.
    import pm.packages

    monkeypatch.setattr(pm.packages, "current_target", lambda: "linux-arm64-bionic")
    entry = _fake_binary(tmp_path)
    assert get_package("just").verify(entry, "linux-arm64-bionic") == ""
    assert get_package("just").verify(tmp_path / "missing", "linux-arm64-bionic") != ""


def test_just_is_optional_and_never_a_default_package():
    # pm.defaults.default_packages is the selection the user installers and
    # `hermes update` draw from; an optional-but-default just would ride every
    # user install. DEVELOPER_TOOLS is the only door in, and only for locks
    # that pin it.
    from pm.defaults import default_packages
    from pm.testenv import DEVELOPER_TOOLS, developer_tools

    package = get_package("just")
    assert package.optional and not package.default
    assert DEVELOPER_TOOLS == ("just",)
    names = Lockfile(lockfile_path()).names()
    assert developer_tools(names) == ["just"]
    assert developer_tools([]) == []
    assert "just" not in default_packages(names, declined_names=frozenset())


def test_every_locked_just_artifact_is_sha256_pinned_to_the_casey_release():
    # Lockfile.artifacts() itself raises on a missing/malformed sha256, so
    # walking every pinned target exercises the pin format; the URL check
    # ties each row to the one upstream release tree for the locked version.
    lockfile = Lockfile(lockfile_path())
    version = lockfile.version("just")
    assert version
    pinned = lockfile.pinned_artifacts("just")
    assert pinned, "pm/lock.json must pin just artifacts"
    for target in pinned:
        rows = lockfile.artifacts("just", target)
        assert rows, target
        for row in rows:
            assert re.fullmatch(r"[a-f0-9]{64}", row["sha256"]), target
            assert f"/casey/just/releases/download/{version}/" in row["url"], target


def test_ci_toolchains_provision_just_only_when_the_lockfile_pins_it(tmp_path):
    from scripts.ci.setup_toolchain import packages, roots

    lockfile = Lockfile(lockfile_path())
    for toolchain in ("python", "node", "all"):
        assert "just" in roots(toolchain, lockfile)
        assert "just" in packages(toolchain, lock=lockfile)
    # An older lockfile without just must still prepare CI (the missing
    # recipe runner surfaces later); it must not invent the tool either.
    stripped = {"schema": 1, "packages": {
        name: Lockfile(lockfile_path())._packages[name]
        for name in lockfile.names() if name != "just"}}
    path = tmp_path / "lock.json"
    path.write_text(json.dumps(stripped), encoding="utf-8")
    for toolchain in ("python", "node", "all"):
        assert "just" not in roots(toolchain, Lockfile(path))


def test_setup_pm_action_exports_the_pinned_just_version_and_path():
    action = (REPO_ROOT / ".github/actions/setup-pm/action.yml").read_text(encoding="utf-8-sig")
    assert "just-version:" in action
    assert "steps.prepare.outputs.just-version" in action
    assert "just-path:" in action
    assert "steps.install.outputs.just-path" in action


def _non_comment_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


@pytest.mark.parametrize("relative,setup_script", [
    ("scripts/install.sh", "setup-hermes.sh"),
    ("scripts/install.ps1", "setup-hermes.ps1"),
])
def test_user_installers_call_pm_directly_and_never_select_the_test_environment(relative, setup_script):
    # The split setup-hermes.sh:18-19 states in a comment, enforced here:
    # user installers drive pm.cli themselves and never pass
    # --test-environment (what makes pm install just), nor delegate to
    # setup-hermes.sh/.ps1, which always pass it. Full-line comments may
    # explain the rule; executable lines may not cross it.
    text = (REPO_ROOT / relative).read_text(encoding="utf-8-sig")
    assert "-m pm.cli" in text, "control: the installer really drives pm.cli"
    assert "--test-environment" not in text
    assert not any(setup_script in line for line in _non_comment_lines(text)), relative


def test_setup_hermes_scripts_select_the_test_environment_by_design():
    # The other half of the split: setup-hermes.sh/.ps1 are the developer
    # entry points and deliberately select the test environment. Pinning
    # that here keeps a change on either side a conscious edit to this file.
    sh = (REPO_ROOT / "setup-hermes.sh").read_text(encoding="utf-8-sig")
    assert 'test_environment="--test-environment"' in sh
    ps1 = (REPO_ROOT / "setup-hermes.ps1").read_text(encoding="utf-8-sig")
    assert '"--test-environment=$TestExtras"' in ps1


def _normalised_dep_name(spec: str) -> str:
    match = re.match(r"\s*([A-Za-z0-9._-]+)", spec)
    return re.sub(r"[-_.]+", "-", match.group(1).lower()) if match else ""


def test_runtime_python_metadata_declares_no_just_dependency():
    # Structured parses, not text search: pyproject prose legitimately
    # contains the English word "just" in comments.
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8-sig"))
    names = {_normalised_dep_name(s) for s in project["project"].get("dependencies", [])}
    for deps in project["project"].get("optional-dependencies", {}).values():
        names.update(_normalised_dep_name(s) for s in deps)
    for deps in project.get("dependency-groups", {}).values():
        names.update(_normalised_dep_name(s) for s in deps if isinstance(s, str))
    names.update(_normalised_dep_name(s) for s in project.get("build-system", {}).get("requires", []))
    assert "ruamel-yaml" in names, "control: dependency collection must see real deps"
    assert "just" not in names

    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8-sig"))
    locked = {re.sub(r"[-_.]+", "-", p["name"].lower()) for p in lock.get("package", [])}
    assert "hermes-agent" in locked, "control: uv.lock package collection"
    assert "just" not in locked


def test_user_facing_javascript_metadata_declares_no_just_dependency():
    manifests = sorted(
        p for p in REPO_ROOT.rglob("package.json")
        if not {"node_modules", ".git", ".venv"} & set(p.parts))
    assert manifests, "control: package.json scan must find manifests"
    checked = 0
    for manifest in manifests:
        data = json.loads(manifest.read_text(encoding="utf-8-sig"))
        for field in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            deps = data.get(field)
            if isinstance(deps, dict):
                checked += len(deps)
                assert "just" not in {name.lower() for name in deps}, \
                    f"{manifest.relative_to(REPO_ROOT)}: {field}"
    assert checked, "control: manifests must declare dependencies"

    lockfile = (REPO_ROOT / "pnpm-lock.yaml").read_text(encoding="utf-8")
    assert re.search(r"(?m)^  '?typescript@", lockfile), "control: pnpm-lock scan"
    assert not re.search(r"(?m)^[ \t]+'?just(?:@[^:'\n]+)?'?\s*:", lockfile)


def test_setup_py_declares_no_just_dependency():
    # setup.py merges its kwargs with pyproject; a dependency declared here
    # would ride every build. It currently declares none.
    tree = ast.parse((REPO_ROOT / "setup.py").read_text(encoding="utf-8-sig"))
    calls = [n for n in ast.walk(tree)
             if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "setup"]
    assert calls, "control: setup.py must call setup()"
    declared: set[str] = set()
    for call in calls:
        for keyword in call.keywords:
            if keyword.arg in {"install_requires", "setup_requires", "extras_require", "dependencies"}:
                for node in ast.walk(keyword.value):
                    if isinstance(node, ast.Constant) and isinstance(node.value, str):
                        declared.add(_normalised_dep_name(node.value))
    assert "just" not in declared


def test_nix_runtime_deps_do_not_include_just():
    # The dev shell may carry just (devDeps); the runtime closure that
    # wraps the shipped binary must never reference it.
    text = (REPO_ROOT / "nix/hermes-agent.nix").read_text(encoding="utf-8-sig")
    start = text.index("runtimeDeps = [")
    block = text[start:text.index("];", start) + 2]
    assert "pmPackages.ripgrep" in block, "control: runtimeDeps slice"
    assert not re.search(r"\bjust\b", block)

