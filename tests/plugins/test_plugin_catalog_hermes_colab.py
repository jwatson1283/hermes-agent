"""The ``hermes-colab`` catalog entry: schema, loader admission, and its config contract.

What these tests cover that the two standalone validators cannot, all offline and GPU-free
(no network, no Colab runtime, no plugin import):

* ``scripts/validate_plugin_catalog.py`` validates the entry standalone. The tests below assert
  the shipped entry passes it **and** that the gate bites — every positive assertion has a
  mutated twin that must be rejected, so a green run cannot be vacuous.
* ``hermes_cli.plugin_catalog`` is the runtime twin of that schema. The entry must round-trip
  through it unchanged, otherwise the installer clones something the marketplace page never
  described.
* The entry's declared capabilities must agree, name for name **and in order**, with the
  ``plugin.yaml`` at the pinned commit (vendored in ``fixtures/hermes-colab``). A user reads the
  first and the loader registers the second; if they disagree the install prompt lies about what
  is being granted. ``provides_middleware`` is the one field the manifest cannot answer — the
  manifest has no middleware declaration — so it is asserted empty and left to the pinned-entry
  CI gate, which imports the plugin and probes it.
* That manifest's ``config_schema`` must be type-sound: every declared default satisfies its own
  declared type, every declared type is actually enforced, and ``validate_config_schema`` stays
  silent on the defaults while naming a wrong-typed or missing required setting.

Bumping the pin is a review event: refresh the fixture alongside the entry and read the diff.
Until the two agree, ``test_entry_capabilities_match_the_pinned_manifest`` fails by design and
names the side that drifted.
"""

from __future__ import annotations

import copy
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

import hermes_yaml as yaml

from hermes_cli.plugin_catalog import (
    entry_capability_summary,
    get_catalog_entry,
    load_catalog,
    search_catalog,
)
from hermes_cli.plugins_manifest import (
    parse_manifest_file,
    requires_hermes_error,
    running_hermes_version,
    validate_config_schema,
)

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "validate_plugin_catalog.py"
ENTRY_PATH = ROOT / "plugin-catalog" / "hermes-colab.yaml"
FIXTURE = Path(__file__).parent / "fixtures" / "hermes-colab" / "plugin.yaml"
PLUGIN_ID = "hermes-colab"

# The 8-tool surface the entry advertises. This is the contract both sides are held to; a pin
# bump that adds or renames a tool must touch this list, the entry and the fixture together.
TOOL_SURFACE = (
    "colab_doctor",
    "colab_run",
    "colab_status",
    "colab_logs",
    "colab_cancel",
    "colab_resume",
    "colab_runtimes",
    "colab_release_runtime",
)
CONFIG_KEYS = {
    "client_id",
    "client_secret",
    "default_accelerator",
    "auto_resume",
    "max_resumes",
    "wait_for_gpu_minutes",
    "max_upload_mb",
    "max_sync_mb",
    "compute_unit_rates",
    "notify_on_finish",
}


def _load_validator():
    """Import the standalone validator without the ``run-in-hermes-env`` shebang it ships with."""
    spec = importlib.util.spec_from_file_location("_validate_plugin_catalog_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None, f"cannot import {SCRIPT}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VALIDATOR = _load_validator()
ENTRY_RAW = yaml.safe_load(ENTRY_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def manifest():
    """The declared surface at the pinned commit, parsed by the real manifest parser."""
    return parse_manifest_file(FIXTURE, FIXTURE.parent, "vendored", "")


@pytest.fixture(scope="module")
def entry():
    loaded = get_catalog_entry(PLUGIN_ID)
    assert loaded is not None, f"{PLUGIN_ID} is not in the catalog"
    return loaded


# ── 1. catalog schema: the shipped entry passes, and the gate is not vacuous ────────────────


def test_live_entry_passes_the_standalone_validator():
    """No errors and no warnings: a warning is an unknown key, i.e. something the gate ignores."""
    errors, warnings = VALIDATOR.validate_file(ENTRY_PATH)
    assert errors == []
    assert warnings == []


def test_the_validator_cli_accepts_the_shipped_entry():
    """The command CI actually runs, on the file CI actually sees."""
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(ENTRY_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().endswith("OK: 1 file(s) valid")


_DROP = object()


def _mutate(tmp_path: Path, key: str, value: object) -> Path:
    data = copy.deepcopy(ENTRY_RAW)
    if value is _DROP:
        del data[key]
    else:
        data[key] = value
    path = tmp_path / f"{PLUGIN_ID}.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("key", "value", "needle"),
    [
        ("sha", "main", "sha 'main' must be exactly 40 lowercase hex characters"),
        ("repo", "git@github.com:PietrangeloManco/hermes-colab.git", "must be an https:// URL"),
        ("subdir", "../plugins", "must be a relative path without '.' or '..' segments"),
        ("tier", "trusted", "tier 'trusted' must be one of"),
        ("category", "colab", "category 'colab' must be one of"),
        ("requires_hermes", "newer than 0.22", "is not a valid comparator spec"),
        ("platforms", ["linux", "beos"], "platforms ['beos'] not in allowed set"),
        ("description", _DROP, "missing required key: description"),
        ("capabilities", {"provides_tools": "colab_run"}, "capabilities.provides_tools must be a list of strings"),
        ("default", True, "default is only allowed on tier official or verified entries"),
        ("docs_url", "http://example.invalid/docs", "must be an https:// URL"),
        ("screenshots", ["http://example.invalid/shot.png"], "screenshots must be a list of https URLs"),
    ],
    ids=[
        "sha-not-a-pin",
        "repo-not-https",
        "subdir-traversal",
        "tier-unknown",
        "category-unknown",
        "requires-hermes-not-a-comparator",
        "platform-unknown",
        "description-missing",
        "capability-not-a-list",
        "default-on-community-tier",
        "docs-url-not-https",
        "screenshot-not-https",
    ],
)
def test_the_gate_rejects_a_regression_in_this_entry(tmp_path, key, value, needle):
    """Each mutation is a realistic way to break this entry; the gate must name the field."""
    errors, _ = VALIDATOR.validate_file(_mutate(tmp_path, key, value))
    assert any(needle in error for error in errors), errors


def test_page_assets_are_pinned_to_the_entry_commit():
    """The Marketplace card fetches these from the entry's own commit, so they cannot drift with a branch."""
    urls = [ENTRY_RAW.get("image") or ""] + list(ENTRY_RAW.get("screenshots") or [])
    assert urls and all(urls), "the entry should keep at least a banner"
    for url in urls:
        assert url.startswith("https://raw.githubusercontent.com/"), url
        assert ENTRY_RAW["sha"] in url, f"{url} is not pinned to the entry sha"


def test_entry_round_trips_through_the_runtime_loader():
    """Loader and validator read the same fields: nothing the entry declares is dropped on load."""
    loaded = load_catalog(ENTRY_PATH.parent)
    matches = [loaded_entry for loaded_entry in loaded if loaded_entry.name == PLUGIN_ID]
    assert len(matches) == 1
    round_tripped = matches[0].to_dict()
    for key, value in ENTRY_RAW.items():
        assert round_tripped[key] == value, f"loader disagrees with the entry on {key!r}"
    assert round_tripped["subdir"] == ""  # absent in the entry = repo root, as the loader reads it


# ── 2. plugin loading: admitted by name, with the surface it declares ───────────────────────


def test_the_catalog_holds_exactly_one_hermes_colab_entry():
    """A second entry under the same name would shadow the first depending on file order."""
    names = [loaded_entry.name for loaded_entry in load_catalog()]
    assert names.count(PLUGIN_ID) == 1


def test_loader_reads_the_pinned_entry(entry):
    assert VALIDATOR.SHA_RE.fullmatch(entry.sha)
    assert entry.subdir == ""  # plugin.yaml and __init__.py live at the repo root
    assert entry.install_identifier == entry.repo  # root plugin: nothing appended to the clone source
    assert entry.tier == "community"
    assert entry.category == "tools"
    assert entry.maintainer
    assert entry.docs_url.startswith("https://")


def test_search_catalog_finds_it_by_intent():
    """`hermes plugins search colab` is how a user reaches this entry at all."""
    assert PLUGIN_ID in [found.name for found in search_catalog("colab")]


def test_this_core_satisfies_the_declared_requires_hermes(entry):
    assert requires_hermes_error({"requires_hermes": entry.requires_hermes}) is None
    # ...and the floor is real: one patch below it, the same gate refuses.
    from hermes_cli.plugins_manifest import version_satisfies

    assert not version_satisfies(entry.requires_hermes, "0.22.6")


def test_capability_summary_names_what_the_user_grants(entry):
    summary = entry_capability_summary(entry)
    for tool in TOOL_SURFACE:
        assert tool in summary
    assert "hook(s): pre_llm_call" in summary
    # Nothing blocks load before setup: the OAuth client is optional_env, not requires_env.
    assert "requires env var(s):" not in summary
    # The disclosure the marketplace page renders must keep the setup step and the cost model.
    assert "hermes auth add hermes-colab:google" in entry.description
    assert "compute units" in entry.description


# ── 3. configuration validation: the declared schema is sound and enforced ──────────────────


def test_pinned_manifest_parses_as_manifest_v2(manifest):
    assert manifest is not None
    assert manifest.name == PLUGIN_ID
    assert manifest.manifest_version == 2
    assert manifest.requires_hermes == ">=0.22.7"
    assert manifest.provides_tools == list(TOOL_SURFACE)
    assert manifest.provides_hooks == ["pre_llm_call"]
    assert manifest.requires_env == []  # optional_env only, so colab_doctor can explain setup


def test_the_oauth_client_is_optional_and_explained(manifest):
    """Setup must not gate the load, and the disclosure must stay usable from `hermes plugins info`."""
    entries = [item if isinstance(item, dict) else {"name": item} for item in manifest.optional_env]
    assert [item["name"] for item in entries] == ["HERMES_COLAB_CLIENT_ID", "HERMES_COLAB_CLIENT_SECRET"]
    for item in entries:
        assert item.get("description"), f"{item['name']} is listed without a description"
        assert item.get("url", "").startswith("https://"), f"{item['name']} is listed without docs"
    by_name = {item["name"]: item for item in entries}
    # The client secret must be masked wherever env values are listed; a client id is not a secret.
    assert by_name["HERMES_COLAB_CLIENT_SECRET"].get("secret") is True


def test_config_schema_declares_the_documented_keys(manifest):
    assert set(manifest.config_schema) == CONFIG_KEYS
    for key, spec in manifest.config_schema.items():
        assert isinstance(spec.get("type"), str), f"{key} declares no type, so nothing can be checked"


def test_every_declared_type_is_enforced(manifest):
    """A declared type the validator does not know is skipped silently — this is the check for that.

    ``object()`` is an instance of nothing, so it must violate every declared type alike.
    """
    for key, spec in manifest.config_schema.items():
        warnings = validate_config_schema(PLUGIN_ID, manifest.config_schema, {key: object()})
        assert len(warnings) == 1, f"{key} (type {spec.get('type')!r}) is not type-checked: {warnings}"
        assert f"plugins.entries.{PLUGIN_ID}.settings.{key}" in warnings[0]
        assert spec["type"] in warnings[0]


def test_every_declared_default_satisfies_its_own_type(manifest):
    """The defaults are what a user who never opens settings actually runs with."""
    defaults = {key: spec["default"] for key, spec in manifest.config_schema.items() if "default" in spec}
    assert set(defaults) == CONFIG_KEYS - {"client_id", "client_secret"}
    assert validate_config_schema(PLUGIN_ID, manifest.config_schema, defaults) == []
    # The two OAuth values are secrets: they must come from the environment or `hermes auth`,
    # never from a baked-in default.
    for secret_key in ("client_id", "client_secret"):
        assert manifest.config_schema[secret_key]["type"] == "secret"
        assert "default" not in manifest.config_schema[secret_key]
        assert manifest.config_schema[secret_key]["env"].startswith("HERMES_COLAB_")


@pytest.mark.parametrize(
    ("key", "value", "declared"),
    [
        ("max_upload_mb", "512", "int"),
        ("max_resumes", True, "int"),  # bool is an int subclass: must not satisfy an int key
        ("auto_resume", 1, "bool"),  # ...and an int must not satisfy a bool key
        ("auto_resume", "yes", "bool"),
        ("compute_unit_rates", ["T4"], "dict"),
        ("default_accelerator", 4, "str"),
    ],
)
def test_a_wrong_typed_setting_is_reported_with_the_key(manifest, key, value, declared):
    warnings = validate_config_schema(PLUGIN_ID, manifest.config_schema, {key: value})
    assert len(warnings) == 1, warnings
    assert f"plugins.entries.{PLUGIN_ID}.settings.{key}" in warnings[0]
    assert f"should be {declared}" in warnings[0]


def test_an_unknown_setting_key_is_not_reported(manifest):
    """Documented blind spot, asserted so it stays a decision rather than a surprise.

    The schema only checks the keys it declares, so a typo (``max_upload_mbs``) is silently
    ignored by the gate — and the plugin's own settings reader only picks up keys it knows, so
    the typo degrades to the default instead of failing loudly. Fix the typo in settings.
    """
    assert validate_config_schema(PLUGIN_ID, manifest.config_schema, {"max_upload_mbs": 1}) == []


def test_a_required_setting_without_a_default_is_reported():
    """The mechanism the plugin does not currently need — proven, so a future ``required`` works."""
    schema = {"token": {"type": "str", "required": True}}
    warnings = validate_config_schema(PLUGIN_ID, schema, {})
    assert len(warnings) == 1 and "token" in warnings[0] and "required" in warnings[0]
    # A required key with a default is satisfiable, so it is not a warning.
    assert validate_config_schema(PLUGIN_ID, {**schema, "token": {"type": "str", "required": True,
                                                                 "default": "x"}}, {}) == []


@pytest.mark.parametrize(
    ("schema", "settings"),
    [
        (None, {}),
        ({}, None),
        ({"key": {"type": "str"}}, ["not", "a", "mapping"]),
        ({"key": "not-a-mapping"}, {"key": 1}),
        ({"key": {"no": "type"}}, {"key": object()}),
    ],
)
def test_validate_config_schema_never_raises_on_garbage(schema, settings):
    """A schema mismatch must warn, never block a load (#64165) — including malformed inputs."""
    assert isinstance(validate_config_schema(PLUGIN_ID, schema, settings), list)


# ── 4. the cross-file contract the two validators cannot see ────────────────────────────────


def test_entry_capabilities_match_the_pinned_manifest(entry, manifest):
    """Marketplace page (entry) vs what actually loads (pinned plugin.yaml): same surface, same order."""
    assert entry.capabilities.provides_tools == list(TOOL_SURFACE) == manifest.provides_tools
    assert entry.capabilities.provides_hooks == ["pre_llm_call"] == manifest.provides_hooks
    assert entry.capabilities.requires_env == manifest.requires_env == []
    # No middleware field in a manifest; the pinned-entry CI gate imports the plugin to prove it.
    assert entry.capabilities.provides_middleware == []


def test_the_version_label_is_the_manifest_version(entry, manifest):
    """``version`` is cosmetic, but it is what the marketplace card shows: it must not be a fiction."""
    assert entry.version == manifest.version


def test_the_entry_is_the_one_this_fixture_was_taken_from(entry):
    """Ties the vendored manifest to the live pin, so the drift guard above is not comparing a stale pair.

    The fixture records the commit it was copied from in its header; if the entry's pin moves
    ahead of it, the surface comparison is no longer evidence about the code users install.
    """
    header = FIXTURE.read_text(encoding="utf-8").split("\n\n", 1)[0]
    assert entry.sha in header, (
        f"plugin-catalog/{PLUGIN_ID}.yaml pins {entry.sha} but fixtures/hermes-colab/plugin.yaml "
        "was copied from another commit — refresh the fixture from the new pin and re-read its diff"
    )
