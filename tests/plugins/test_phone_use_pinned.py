"""hermes-phone-use: catalog entry + vendored pin integration tests.

The catalog entry (merged via PR #152379) originally pinned a2fc998c4a23351d8659654d8db3338a05a8b349 of
brucexu-eth/hermes-phone-use; it is now re-pinned to the RedWar Studio fork commit that carries the
vendored patched tree at plugins/hermes-phone-use (upstream is still 600s there).
`tests/plugins/fixtures/phone-use-pin-<sha>/` holds the upstream pin so these tests run offline
against the upstream source, and the fork-pin tree equality test checks the catalog ships the
bundled (300s) tree, not the upstream one.

Invariants enforced here:

- the catalog entry validates under the structural schema and describes exactly what the vendored
  plugin declares (tools/hooks/middleware/requires_env), including the disclosure text;
- every vendored file matches PIN.json, and the tree equals the upstream pin (GitHub archive) when
  the network is available (skips otherwise — offline hash pinning still applies);
- the bundled plugins/hermes-phone-use tree is authoritative and matches the hashes recorded in
  PIN.json['shipped_files'], and it deviates from the upstream pin only in the three documented
  local patches (otherwise the catalog pin and the shipped tree can drift silently);
- the full plugin admission (`hermes plugins validate --catalog-entry`) passes 16/16 with no
  warnings on the vendored tree, and rejects a tree that registers an undeclared tool;
- the vendored plugin's own suite passes (run in-process on a tmp copy: the repo's sandboxed
  HERMES_HOME makes its tmp_path assertion fail, so the fixture's conftest.py ignores it in-repo).
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import subprocess
import tarfile
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import hermes_yaml as yaml
from hermes_cli import plugin_catalog as pc
from hermes_cli.plugin_validate import validate_plugin_dir

PIN_SHA = "a2fc998c4a23351d8659654d8db3338a05a8b349"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / f"phone-use-pin-{PIN_SHA}"
REPO_ROOT = Path(__file__).resolve().parents[2]
ENTRY = REPO_ROOT / "plugin-catalog" / "hermes-phone-use.yaml"
UPSTREAM = "https://github.com/brucexu-eth/hermes-phone-use"
# The catalog is re-pinned to RedWar Studio's fork of hermes-agent, which carries the vendored
# patched plugin in plugins/hermes-phone-use. Upstream is still at PIN_SHA with 600s, so the
# catalog does not install it.
FORK_REPO = "https://github.com/jwatson1283/hermes-agent"
FORK_SHA = "73155a5ba5074f82a0e926e46693caa4521aa4cf"
CATALOG_SUBDIR = "plugins/hermes-phone-use"

# Harness files in the fixture, not part of the upstream pin.
HARNESS_FILES = {"PIN.json", "VENDORED.md", "conftest.py"}

# The 16 checks `hermes plugins validate` prints for this entry; every one must be ok.
EXPECTED_CHECKS = {
    "manifest",
    "manifest fields",
    "dashboard token routes",
    "requires_hermes",
    "config schema",
    "requires_env",
    "oauth",
    "loadable",
    "python dependencies",
    "capability probe",
    "declared tools",
    "declared hooks",
    "declared middleware",
    "built-in tool collisions",
    "security scan",
    "no core override",
}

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

# The bundled plugins/hermes-phone-use tree is the upstream pin plus exactly these files.
DOCUMENTED_SHIPPED_PATCHES = {
    "__init__.py",
    "README.md",
    "skills/phone-use/SKILL.md",
}


def _shipped_tree() -> dict[str, str]:
    """Hashes of the bundled plugin tree (the shipped artifact), excluding caches."""
    shipped = REPO_ROOT / "plugins" / "hermes-phone-use"
    return {
        path.relative_to(shipped).as_posix(): _sha256(path)
        for path in shipped.rglob("*")
        if path.is_file()
        and "__pycache__" not in path.parts
        and ".pytest_cache" not in path.parts
    }


def test_shipped_tree_matches_pin_manifest():
    """The bundled plugin tree is authoritative; PIN.json records its hashes so an unrecorded
    edit fails here instead of shipping silently next to a stale catalog pin."""
    recorded = _pin().get("shipped_files")
    assert recorded, "PIN.json must record the shipped tree hashes under shipped_files"
    assert _shipped_tree() == recorded, (
        "plugins/hermes-phone-use differs from the recorded shipped hashes; update "
        "PIN.json['shipped_files'] in the same commit as any bundled-plugin change"
    )


def test_shipped_tree_deviates_from_upstream_pin_only_where_documented():
    """The shipped tree is the upstream pin plus the recorded local patch set, nothing else."""
    pin_files = _pin()["files"]
    shipped = _shipped_tree()
    assert set(shipped) == set(pin_files), (
        f"shipped tree vs upstream pin: only in shipped={sorted(set(shipped) - set(pin_files))}, "
        f"only in pin={sorted(set(pin_files) - set(shipped))}"
    )
    changed = {rel for rel, digest in shipped.items() if pin_files[rel] != digest}
    assert changed == DOCUMENTED_SHIPPED_PATCHES, (
        f"unrecorded drift from the upstream pin: {sorted(changed)}"
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _pin() -> dict:
    return json.loads((FIXTURE / "PIN.json").read_text(encoding="utf-8"))


def _entry() -> dict:
    return yaml.safe_load(ENTRY.read_text(encoding="utf-8"))


def _manifest() -> dict:
    return yaml.safe_load((FIXTURE / "plugin.yaml").read_text(encoding="utf-8"))


def _pin_files() -> set[str]:
    """The pin tree (upstream files only), excluding pytest caches and harness files."""
    return {
        path.relative_to(FIXTURE).as_posix()
        for path in FIXTURE.rglob("*")
        if path.is_file()
        and "__pycache__" not in path.parts
        and ".pytest_cache" not in path.parts
        and path.name not in HARNESS_FILES
    }


def _entry_object() -> pc.PluginCatalogEntry:
    entry = pc.entry_from_mapping(_entry(), "catalog-entry")
    assert entry is not None, "catalog entry failed to parse"
    return entry


def _upstream_tree() -> dict[str, str]:
    """Hashes of the upstream pin's files, fetched from the GitHub archive (no git subprocess)."""
    url = f"{UPSTREAM}/archive/{PIN_SHA}.tar.gz"
    try:
        data = urllib.request.urlopen(url, timeout=60).read()
    except (urllib.error.URLError, OSError) as exc:
        pytest.skip(
            f"upstream archive unreachable ({exc}); offline hash pinning still applies"
        )

    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        root = next(
            member.name.split("/")[0] for member in archive.getmembers() if member.name
        )
        upstream: dict[str, str] = {}
        for member in archive.getmembers():
            if not member.isfile() or not member.name.startswith(root + "/"):
                continue
            handle = archive.extractfile(member)
            assert handle is not None, f"unreadable tar member: {member.name}"
            upstream[member.name[len(root) + 1 :]] = hashlib.sha256(
                handle.read()
            ).hexdigest()
    return upstream


@pytest.mark.allow_real_home_io
def test_catalog_entry_validates_and_matches_pin():
    module = _validator_module()
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        rc = module.main([str(ENTRY)])
    output = stdout.getvalue()
    assert rc == 0, output
    assert "OK: 1 file(s) valid" in output

    entry, manifest, pin = _entry(), _manifest(), _pin()
    # PIN.json records the upstream vendored source; the catalog entry is re-pinned to the fork
    # commit that carries the patched vendored tree (see the catalog yaml comment).
    assert pin["pin_sha"] == PIN_SHA
    assert pin["plugin"] == entry["name"] == manifest["name"] == "hermes-phone-use"
    assert pin["upstream"] == UPSTREAM
    assert pin["version"] == entry["version"] == manifest["version"] == "0.2.0"
    assert entry["repo"] == FORK_REPO
    assert entry["sha"] == FORK_SHA
    assert entry["subdir"] == CATALOG_SUBDIR
    assert entry["requires_hermes"] == manifest["requires_hermes"] == ">=0.22.7"
    assert entry["maintainer"] == "jwatson1283"
    assert entry["tier"] == "community"
    assert entry["category"] == "tools"
    assert entry["title"] == "Hermes Phone Use"

    caps = entry["capabilities"]
    assert caps["provides_tools"] == manifest["provides_tools"] == TOOLS
    assert caps["provides_hooks"] == manifest.get("provides_hooks", []) == []
    assert caps["provides_middleware"] == manifest.get("provides_middleware", []) == []
    assert (
        [env["name"] for env in manifest["requires_env"]]
        == caps["requires_env"]
        == ["PINKY_TOKEN"]
    )

    description = entry["description"]
    for marker in ("Disclosure", "PINKY_TOKEN", "5 minutes", "no shell commands"):
        assert marker in description, (
            f"catalog description lost its disclosure marker: {marker!r}"
        )


def _git_show_bytes(sha: str, path: str) -> bytes | None:
    """Read a blob at sha:path from the local object database; None if not present."""
    try:
        return subprocess.run(
            ["git", "show", f"{sha}:{path}"],
            cwd=REPO_ROOT,
            check=True,
            capture_output=True,
        ).stdout
    except subprocess.CalledProcessError:
        return None


def _catalog_pin_tree() -> dict[str, str] | None:
    """Hashes of plugins/hermes-phone-use at the catalog fork pin (None if not fetched)."""
    if _git_show_bytes(FORK_SHA, f"{CATALOG_SUBDIR}/plugin.yaml") is None:
        return None
    tree = {}
    for rel in _shipped_tree():
        blob = _git_show_bytes(FORK_SHA, f"{CATALOG_SUBDIR}/{rel}")
        assert blob is not None, f"catalog pin is missing {rel}"
        tree[rel] = hashlib.sha256(blob).hexdigest()
    return tree


def test_catalog_pin_carries_the_shipped_tree():
    """The catalog install is the fork's subdir tree: it must equal the bundled tree that
    PIN.json records (the 300s patched build), not the upstream a2fc998c tree (600s)."""
    catalog_tree = _catalog_pin_tree()
    if catalog_tree is None:
        pytest.skip(
            "fork commit not present in this checkout; catalog install verified separately"
        )
    assert catalog_tree == _shipped_tree(), (
        "catalog pin tree != bundled tree; re-vendor or update PIN.json/catalog together"
    )


def _validator_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "validate_plugin_catalog_under_test",
        REPO_ROOT / "scripts/validate_plugin_catalog.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_vendored_files_match_pin_manifest():
    pin = _pin()
    vendored = _pin_files()
    assert vendored == set(pin["files"]), (
        f"vendored tree != PIN.json: missing={sorted(set(pin['files']) - vendored)} "
        f"extra={sorted(vendored - set(pin['files']))}"
    )
    for rel, expected in pin["files"].items():
        assert _sha256(FIXTURE / rel) == expected, f"hash changed: {rel}"


@pytest.mark.allow_network
def test_vendored_tree_matches_upstream_pin():
    """Compare against the upstream pin's GitHub archive (read-only, exact SHA)."""
    upstream = _upstream_tree()
    vendored = _pin_files()
    assert vendored == set(upstream), (
        f"vendored tree != upstream pin: missing={sorted(set(upstream) - vendored)} "
        f"extra={sorted(vendored - set(upstream))}"
    )
    for rel, expected in upstream.items():
        assert _sha256(FIXTURE / rel) == expected, (
            f"vendored {rel} differs from the pin"
        )


@pytest.mark.allow_real_home_io
def test_catalog_entry_passes_full_plugin_admission():
    # The capability probe runs in a subprocess; the repo's home-I/O guard trips on its own
    # CLI-launcher introspection in this environment (pre-existing: undo-send's clone test
    # fails the same way). This test only reads the fixture and writes tmp_path.
    report = validate_plugin_dir(FIXTURE, None, _entry_object())
    checks = {name: ok for name, ok, _ in report.checks}

    missing = EXPECTED_CHECKS - set(checks)
    assert not missing, f"admission did not run: {sorted(missing)}"
    failed = sorted(name for name in EXPECTED_CHECKS if not checks[name])
    assert failed == [], f"admission failed: {failed}"
    assert report.exit_code == 0, report.to_dict()
    assert report.warnings == [], report.warnings


@pytest.mark.allow_real_home_io
def test_admission_rejects_undeclared_tool(tmp_path: Path):
    """Negative control: the admission must catch a vendored tree that registers an undeclared tool."""
    plugin = tmp_path / "plugin"
    shutil.copytree(FIXTURE, plugin)
    (plugin / "conftest.py").unlink(missing_ok=True)

    source = (plugin / "__init__.py").read_text(encoding="utf-8")
    marker = "    ctx.register_system_prompt_section("
    assert marker in source, (
        "plugin register() layout changed; update the injection point"
    )
    injected = (
        '    ctx.register_tool(name="phone_extra", toolset=PLUGIN, '
        'schema={"name": "phone_extra", "description": "injected", '
        '"parameters": {"type": "object", "properties": {}}}, '
        'handler=lambda args, **_: "x", check_fn=None)\n'
    ) + marker
    (plugin / "__init__.py").write_text(
        source.replace(marker, injected), encoding="utf-8"
    )

    report = validate_plugin_dir(plugin, None, _entry_object())
    checks = {name: ok for name, ok, _ in report.checks}
    assert checks.get("declared tools") is False, (
        "admission did not reject the undeclared tool"
    )
    assert report.exit_code != 0


def test_catalog_capabilities_match_vendored_manifest():
    entry, manifest = _entry(), _manifest()
    caps = entry["capabilities"]
    assert caps["provides_tools"] == manifest["provides_tools"]
    assert caps["provides_hooks"] == manifest.get("provides_hooks", [])
    assert caps["provides_middleware"] == manifest.get("provides_middleware", [])
    assert [env["name"] for env in manifest["requires_env"]] == caps["requires_env"]

    for kind, values in (
        ("tools", caps["provides_tools"]),
        ("hooks", caps["provides_hooks"]),
        ("middleware", caps["provides_middleware"]),
    ):
        assert len(values) == len(set(values)), f"duplicate {kind} in the catalog entry"
    assert len(caps["provides_tools"]) == 14


def _rename_vendored_test(work: Path) -> None:
    """Rename the vendored test in a temp copy so pytest's module basename does not collide
    with the repo's canonical tests/test_plugin.py. The fixture itself stays byte-identical;
    only the temp copy is renamed (the pin hashes the fixture, not this copy)."""
    vendored = work / "tests" / "test_plugin.py"
    vendored.rename(work / "tests" / "test_plugin_upstream.py")


@pytest.mark.allow_real_home_io
def test_vendored_upstream_suite_passes(tmp_path: Path, capsys):
    """The pinned plugin's own suite, run in-process on a tmp copy outside the repo.

    The repo's sandboxed HERMES_HOME creates ``<tmp>/hermes_test`` and breaks the upstream
    test's ``tmp_path`` assertion, so the fixture's conftest.py is deleted and the suite runs
    isolated (all 10 tests pass there).

    The vendored test is renamed in the temp copy before pytest.main: when the repo also has
    ``plugins/hermes-phone-use/tests/test_plugin.py``, pytest imports both as the module
    ``test_plugin`` and the combined run dies with an import file mismatch / Interrupted.
    """
    work = tmp_path / "pin"
    shutil.copytree(FIXTURE, work)
    (work / "conftest.py").unlink()
    _rename_vendored_test(work)

    rc = pytest.main(
        [
            str(work / "tests" / "test_plugin_upstream.py"),
            "-q",
            "-p",
            "no:cacheprovider",
            "--rootdir",
            str(work),
        ],
    )
    output = capsys.readouterr().out
    assert rc == 0, output[-4000:]
    assert " passed" in output, output
    assert "failed" not in output, output


def test_suite_runner_renames_vendored_test_out_of_the_collision(tmp_path: Path):
    """Regression for the combined-suite failure: pytest keys modules by basename, so the
    vendored test_plugin.py collided with the repo's canonical test_plugin.py (1 failed,
    16 passed with an import file mismatch). The temp copy must be renamed and the fixture
    must stay untouched."""
    work = tmp_path / "pin"
    shutil.copytree(FIXTURE, work)
    _rename_vendored_test(work)
    assert not (work / "tests" / "test_plugin.py").exists()
    assert (work / "tests" / "test_plugin_upstream.py").is_file()
    assert (FIXTURE / "tests" / "test_plugin.py").is_file(), (
        "fixture must stay byte-identical"
    )
