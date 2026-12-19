"""The evaluation-ledger catalog entry: registration, schema, lookup, rendering, edge cases.

The live entry (plugin-catalog/evaluation-ledger.yaml) pins
plugins/evaluation-ledger at 48befeaf71f0bfed7916553d1a511c81a37a9c4b in
1anter/hermes-research-plugins (subdir plugins/evaluation-ledger). The plugin source is not
vendored in this repo, so the behavioural side of the contract is tested against a byte-pinned
snapshot (tests/plugins/fixtures/evaluation_ledger_pinned — see its PROVENANCE.md); this file
covers the catalog side and the entry↔manifest agreement that ties the two together.

Success paths: registration, lookup, search, install-prompt summary, docs rendering.
Failure paths: schema rejection and runtime rejection of malformed entries, unparseable YAML.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import hermes_cli.plugin_catalog as pc
import hermes_yaml as yaml

SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import validate_plugin_catalog as schema_validator

FIXTURE = REPO_ROOT / "tests/plugins/fixtures/evaluation_ledger_pinned"
ENTRY_PATH = REPO_ROOT / "plugin-catalog/evaluation-ledger.yaml"

EXPECTED_SHA = "48befeaf71f0bfed7916553d1a511c81a37a9c4b"
EXPECTED_REPO = "https://github.com/1anter/hermes-research-plugins"
EXPECTED_SUBDIR = "plugins/evaluation-ledger"
EXPECTED_VERSION = "0.2.0"
EXPECTED_REQUIRES_HERMES = ">=0.23.0"
EXPECTED_MAINTAINER = "1anter"
EXPECTED_TOOLS = ["evaluation_artifact", "evaluation_check", "evaluation_report"]
EXPECTED_HOOKS = ["post_api_request", "api_request_error", "post_tool_call"]


def _entry() -> pc.PluginCatalogEntry:
    entry = pc.get_catalog_entry("evaluation-ledger")
    assert entry is not None, (
        "evaluation-ledger must be registered in the in-tree catalog"
    )
    return entry


def _manifest() -> dict[str, Any]:
    return yaml.safe_load((FIXTURE / "plugin.yaml").read_text(encoding="utf-8"))


def _live_entry_data() -> dict[str, Any]:
    return yaml.safe_load(ENTRY_PATH.read_text(encoding="utf-8"))


def _write_entry(
    tmp_path: Path, data: dict[str, Any], name: str = "entry.yaml"
) -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _mutate(
    mutator: Callable[[dict[str, Any]], None],
) -> Callable[[dict[str, Any]], None]:
    def apply(data: dict[str, Any]) -> None:
        mutator(data)

    return apply


def _schema_report(
    path: Path, capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, Any]]:
    rc = schema_validator.main([str(path), "--json"])
    payload = json.loads(capsys.readouterr().out)
    return rc, payload


# --- registration -------------------------------------------------------------


def test_live_entry_registers_with_the_pinned_metadata():
    entry = _entry()
    assert entry.sha == EXPECTED_SHA
    assert entry.repo == EXPECTED_REPO
    assert entry.subdir == EXPECTED_SUBDIR
    assert entry.tier == "community"
    assert entry.category == "tools"
    assert entry.version == EXPECTED_VERSION
    assert entry.requires_hermes == EXPECTED_REQUIRES_HERMES
    assert entry.maintainer == EXPECTED_MAINTAINER
    assert entry.install_identifier == f"{EXPECTED_REPO}#{EXPECTED_SUBDIR}"
    assert entry.capabilities.provides_tools == EXPECTED_TOOLS
    assert entry.capabilities.provides_hooks == EXPECTED_HOOKS
    assert entry.capabilities.provides_middleware == []
    assert entry.capabilities.requires_env == []
    # Community experimental entry: never default-installed, never onboarding, README docs exist.
    assert entry.default is False
    assert entry.onboarding is False
    assert entry.readme is True


def test_live_entry_is_the_only_evaluation_ledger_entry():
    entries = pc.load_catalog()
    assert [e.name for e in entries if e.name == "evaluation-ledger"] == [
        "evaluation-ledger"
    ]
    # The shipped catalog must not carry duplicate names: lookup would be ambiguous.
    names = [e.name for e in entries]
    assert len(names) == len(set(names))


def test_entry_matches_the_pinned_plugin_manifest():
    manifest = _manifest()
    entry = _entry()
    assert manifest["name"] == entry.name == "evaluation-ledger"
    assert manifest["version"] == entry.version == EXPECTED_VERSION
    assert (
        manifest["requires_hermes"] == entry.requires_hermes == EXPECTED_REQUIRES_HERMES
    )
    assert (
        list(manifest["provides_tools"])
        == entry.capabilities.provides_tools
        == EXPECTED_TOOLS
    )
    assert (
        list(manifest["provides_hooks"])
        == entry.capabilities.provides_hooks
        == EXPECTED_HOOKS
    )
    assert (
        manifest.get("provides_middleware", [])
        == entry.capabilities.provides_middleware
        == []
    )
    assert manifest.get("requires_env", []) == entry.capabilities.requires_env == []
    assert manifest["license"] == "MIT"
    # The manifest lives at the pinned subdir of the pinned repo.
    assert entry.subdir == f"plugins/{manifest['name']}"
    # The entry's privacy claim matches the manifest's opt-in config default.
    observe = manifest["config_schema"]["observe_usage"]
    assert observe["type"] == "bool"
    assert observe["default"] is False


def test_vendored_snapshot_matches_the_entry_pin_and_checksums():
    provenance = (FIXTURE / "PROVENANCE.md").read_text(encoding="utf-8")
    pinned = re.search(r"\b([0-9a-f]{40})\b", provenance)
    assert pinned is not None, "PROVENANCE.md must record the pinned commit"
    assert pinned.group(1) == EXPECTED_SHA, "catalog pin and snapshot pin disagree"
    assert EXPECTED_REPO in provenance

    for line in (FIXTURE / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, name = line.split()
        assert hashlib.sha256((FIXTURE / name).read_bytes()).hexdigest() == digest, name


# --- vendored snapshot completeness -------------------------------------------

PINNED_SUBDIR_FILES = ("LICENSE", "README.md", "__init__.py", "common.py", "plugin.yaml")
HARNESS_FILES = ("PROVENANCE.md", "SHA256SUMS")
# Hashes of the five upstream files at the pin, re-verified against fresh downloads.
EXPECTED_FIXTURE_HASHES = {
    "LICENSE": "5c0186f2bf6d36b742ea6032cb2530d5476b49079e6f68ceb5a0d0f7eee76677",
    "README.md": "8e37cf705ce5d5717ae1958fcc34e04cad473cfb22b57502641f265bdafb7da0",
    "__init__.py": "9cf476910b1ae72a3f7fc6a36197ac6d72aeaa9ce289d885a8b919cdd8932b6d",
    "common.py": "2a9d2b64f6518f9e27ff694d4dc1f8deae8bdd562a4deaf8f1d8a10151dfde8f",
    "plugin.yaml": "2acdf4bceb6d214e6b0c37e4ecc2e24d406cc338b7844d5c656febc40c226276",
}


def test_fixture_is_the_complete_pinned_subdir_with_no_extras():
    """The snapshot must equal the pinned subdir plus this repo's two harness files.

    The old test checked the SHA in PROVENANCE.md and whatever SHA256SUMS listed, so a
    missing file (README.md) slipped through 4/5. This pins the file set, every file
    hash, and the SHA256SUMS <-> fixture bijection in both directions.
    """
    on_disk = {p.name for p in FIXTURE.iterdir() if p.is_file()}
    expected = set(PINNED_SUBDIR_FILES) | set(HARNESS_FILES)
    assert on_disk == expected, (
        "fixture file set mismatch: "
        f"missing={sorted(expected - on_disk)} extra={sorted(on_disk - expected)}"
    )
    assert not (FIXTURE / "__pycache__").exists(), (
        "fixture must stay source-only: remove __pycache__ "
        "(the behavioural suite sets sys.dont_write_bytecode to keep it that way)"
    )

    for name in PINNED_SUBDIR_FILES:
        actual = hashlib.sha256((FIXTURE / name).read_bytes()).hexdigest()
        assert actual == EXPECTED_FIXTURE_HASHES[name], (
            f"{name} is not the pinned upstream file at {EXPECTED_SHA}"
        )

    sums = [
        line.split()
        for line in (FIXTURE / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert all(len(entry) == 2 for entry in sums), "SHA256SUMS lines must be '<sha256>  <name>'"
    names = [entry[1] for entry in sums]
    assert len(names) == len(set(names)), "SHA256SUMS contains duplicate entries"
    assert set(names) == set(PINNED_SUBDIR_FILES), (
        "SHA256SUMS coverage mismatch: "
        f"missing={sorted(set(PINNED_SUBDIR_FILES) - set(names))} "
        f"extra={sorted(set(names) - set(PINNED_SUBDIR_FILES))}"
    )
    for digest, name in sums:
        assert hashlib.sha256((FIXTURE / name).read_bytes()).hexdigest() == digest, name
        assert digest == EXPECTED_FIXTURE_HASHES[name], name


# --- schema validation (standalone) -------------------------------------------


def test_entry_passes_the_standalone_schema_validator(
    capsys: pytest.CaptureFixture[str],
):
    rc, report = _schema_report(ENTRY_PATH, capsys)
    assert rc == 0
    assert report["ok"] is True
    assert len(report["files"]) == 1
    assert report["files"][0]["ok"] is True
    assert report["files"][0]["errors"] == []


def test_validator_rejects_unparseable_yaml(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    broken = tmp_path / "broken.yaml"
    broken.write_text("name: [unclosed\n  - x\n", encoding="utf-8")
    rc, report = _schema_report(broken, capsys)
    assert rc == 1
    assert report["ok"] is False
    assert report["files"][0]["errors"]


MUTATIONS: list[tuple[str, Callable[[dict[str, Any]], None], tuple[str, ...]]] = [
    (
        "sha_short",
        _mutate(lambda d: d.__setitem__("sha", d["sha"][:7])),
        ("40 lowercase hex",),
    ),
    (
        "sha_non_hex",
        _mutate(lambda d: d.__setitem__("sha", "z" * 40)),
        ("40 lowercase hex",),
    ),
    (
        "repo_not_https",
        _mutate(
            lambda d: d.__setitem__("repo", d["repo"].replace("https://", "http://"))
        ),
        ("https://",),
    ),
    (
        "tier_unknown",
        _mutate(lambda d: d.__setitem__("tier", "platinum")),
        ("must be one of",),
    ),
    (
        "category_unknown",
        _mutate(lambda d: d.__setitem__("category", "infra")),
        ("must be one of",),
    ),
    (
        "name_invalid",
        _mutate(lambda d: d.__setitem__("name", "Evaluation Ledger")),
        ("must match",),
    ),
    ("missing_sha", _mutate(lambda d: d.pop("sha")), ("missing required key: sha",)),
    ("missing_name", _mutate(lambda d: d.pop("name")), ("missing required key: name",)),
    (
        "tools_not_list",
        _mutate(
            lambda d: d["capabilities"].__setitem__(
                "provides_tools", "evaluation_artifact"
            )
        ),
        ("must be a list of strings",),
    ),
    (
        "middleware_not_list",
        _mutate(lambda d: d["capabilities"].__setitem__("provides_middleware", "x")),
        ("must be a list of strings",),
    ),
    (
        "requires_hermes_invalid",
        _mutate(lambda d: d.__setitem__("requires_hermes", "0.23.0")),
        ("not a valid comparator spec",),
    ),
]


@pytest.mark.parametrize(
    ("label", "mutate", "expected"), MUTATIONS, ids=[m[0] for m in MUTATIONS]
)
def test_malformed_entries_are_rejected_by_the_schema_validator(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    label: str,
    mutate: Callable[[dict[str, Any]], None],
    expected: tuple[str, ...],
):
    data = _live_entry_data()
    mutate(data)
    path = _write_entry(tmp_path, data)
    rc, report = _schema_report(path, capsys)
    assert rc == 1, f"{label} should fail schema validation"
    assert report["ok"] is False
    errors = " ".join(report["files"][0]["errors"])
    for needle in expected:
        assert needle in errors, f"{label}: expected {needle!r} in {errors!r}"


# --- runtime loader (same contract, entry_from_mapping) ------------------------


RUNTIME_MUTATIONS: list[tuple[str, Callable[[dict[str, Any]], None]]] = [
    ("sha_short", _mutate(lambda d: d.__setitem__("sha", d["sha"][:7]))),
    (
        "repo_not_https",
        _mutate(
            lambda d: d.__setitem__("repo", d["repo"].replace("https://", "http://"))
        ),
    ),
    ("tier_unknown", _mutate(lambda d: d.__setitem__("tier", "platinum"))),
    ("category_unknown", _mutate(lambda d: d.__setitem__("category", "infra"))),
    ("name_invalid", _mutate(lambda d: d.__setitem__("name", "Evaluation Ledger"))),
    ("missing_sha", _mutate(lambda d: d.pop("sha"))),
    ("missing_name", _mutate(lambda d: d.pop("name"))),
]


@pytest.mark.parametrize(
    ("label", "mutate"), RUNTIME_MUTATIONS, ids=[m[0] for m in RUNTIME_MUTATIONS]
)
def test_runtime_loader_rejects_the_same_malformed_entries(
    tmp_path: Path, label: str, mutate: Callable[[dict[str, Any]], None]
):
    data = _live_entry_data()
    mutate(data)
    _write_entry(tmp_path, data)
    # The loader must drop the entry rather than silently install a broken pin.
    assert pc.get_catalog_entry("evaluation-ledger", tmp_path) is None
    assert pc.load_catalog(tmp_path) == []


def test_runtime_loader_accepts_the_live_entry_and_looks_it_up():
    entry = _entry()
    assert pc.get_catalog_entry("evaluation-ledger") == entry
    assert pc.get_catalog_entry("no-such-plugin-xyz") is None
    assert entry.install_identifier == f"{EXPECTED_REPO}#{EXPECTED_SUBDIR}"
    assert entry.to_dict()["name"] == "evaluation-ledger"
    assert entry.to_dict()["sha"] == EXPECTED_SHA


def test_community_entry_cannot_be_marked_default(tmp_path: Path):
    data = _live_entry_data()
    data["default"] = True
    _write_entry(tmp_path, data)
    entry = pc.get_catalog_entry("evaluation-ledger", tmp_path)
    assert entry is not None
    # Runtime ignores default:true for community entries (only official/verified ship by default).
    assert entry.default is False


# --- lookup / search ----------------------------------------------------------


def test_search_and_filter_find_the_entry_by_name_description_and_tool():
    catalog = pc.load_catalog()
    assert [e.name for e in pc.filter_entries(catalog, "evaluation_artifact")] == [
        "evaluation-ledger"
    ]
    # The disclosure phrase is unique to this entry; bare words like "ledger"/"artifact"
    # match hundreds of unrelated catalog entries.
    assert [e.name for e in pc.filter_entries(catalog, "privacy-minimized")] == [
        "evaluation-ledger"
    ]
    assert [e.name for e in pc.filter_entries(catalog, "")] == [e.name for e in catalog]
    assert pc.filter_entries(catalog, "zzz-no-such-plugin-xyz") == []
    # Search is case-insensitive and covers name/description/tools.
    assert [e.name for e in pc.search_catalog("EVALUATION-LEDGER")] == [
        "evaluation-ledger"
    ]
    assert "evaluation-ledger" in [e.name for e in pc.search_catalog("artifact")]


def test_install_prompt_summary_states_the_grants():
    summary = pc.entry_capability_summary(_entry())
    assert "evaluation-ledger (community, maintained by 1anter)" in summary
    for tool in EXPECTED_TOOLS:
        assert tool in summary
    for hook in EXPECTED_HOOKS:
        assert hook in summary
    assert "registers tool(s):" in summary and "hook(s):" in summary
    assert "Requires Hermes >=0.23.0" in summary
    assert "This plugin" in summary


def test_entry_disclosure_states_privacy_and_retention_claims():
    description = _entry().description.lower()
    # These are the user-visible claims AC-12/AC-13 rest on; keep them literal.
    assert "nothing leaves the machine" in description
    assert "no automatic deletion" in description
    assert "observe_usage" in description
    assert "off by default" in description
    assert "sqlite" in description


# --- rendering (docs site pipeline) -------------------------------------------


def _load_docs_extractor():
    import importlib.util

    path = REPO_ROOT / "apps/docs/scripts/extract-plugins.py"
    spec = importlib.util.spec_from_file_location("extract_plugins_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_docs_renderer_emits_the_entry_with_camel_case_capabilities(tmp_path: Path):
    extractor = _load_docs_extractor()
    # Git commit dates aren't part of the entry contract; stub them so the test needs no repo
    # history (and no subprocess under the test harness' process guard).
    extractor.load_git_dates = lambda catalog_dir: {}
    out = tmp_path / "docs"
    assert extractor.main(catalog_dir=REPO_ROOT / "plugin-catalog", output_dir=out) == 0

    page = json.loads((out / "plugins.json").read_text(encoding="utf-8"))
    raw = json.loads((out / "plugin-catalog.json").read_text(encoding="utf-8"))
    hit = next(e for e in page if e["name"] == "evaluation-ledger")
    raw_hit = next(e for e in raw["entries"] if e["name"] == "evaluation-ledger")

    assert hit["sha"] == EXPECTED_SHA
    assert hit["shaShort"] == EXPECTED_SHA[:7]
    assert hit["tier"] == "community"
    assert hit["category"] == "tools"
    assert hit["version"] == EXPECTED_VERSION
    assert hit["requiresHermes"] == EXPECTED_REQUIRES_HERMES
    assert hit["maintainerSlug"] == EXPECTED_MAINTAINER
    assert hit["installCommand"] == "hermes plugins install evaluation-ledger"
    assert hit["capabilities"] == {
        "providesTools": EXPECTED_TOOLS,
        "providesHooks": EXPECTED_HOOKS,
        "providesMiddleware": [],
        "requiresEnv": [],
    }
    # README link is pinned to the exact commit and subdir, never a moving branch.
    assert hit["readmeUrl"] == (
        f"https://raw.githubusercontent.com/1anter/hermes-research-plugins/{EXPECTED_SHA}/"
        f"{EXPECTED_SUBDIR}/README.md"
    )
    # The raw catalog keeps snake_case and stays consistent with the parsed entry.
    assert raw_hit["sha"] == EXPECTED_SHA
    assert raw_hit["capabilities"]["provides_tools"] == EXPECTED_TOOLS
    assert raw_hit["capabilities"]["provides_hooks"] == EXPECTED_HOOKS
    assert len(page) == len(raw["entries"])
