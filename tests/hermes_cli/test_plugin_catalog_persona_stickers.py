"""The hermes-persona-stickers catalog entry: identity, pin, capabilities, imagery rules.

The entry is data-only (plugin-catalog/**); the plugin source is not vendored here, so the
capability assertions pin the surface the plugin's plugin.yaml advertises at PINNED_SHA. A
SHA bump is a new PR (catalog rule 4) and must update PINNED_SHA here.
"""

from __future__ import annotations

import importlib.util
import string
from pathlib import Path

import pytest

from hermes_cli import plugin_catalog as pc

REPO_ROOT = Path(__file__).resolve().parents[2]
ENTRY_PATH = REPO_ROOT / "plugin-catalog" / "hermes-persona-stickers.yaml"
VALIDATOR_PATH = REPO_ROOT / "scripts" / "validate_plugin_catalog.py"

PINNED_SHA = "7db126a7bfb51d21e53d1520da46c346b0a72611"
TOOL = "generate_persona_sticker"
REPO = "https://github.com/EricBlack47/hermes-persona-stickers"


def _load_validator():
    """Import the standalone validator by path (it is a script, not a package)."""
    spec = importlib.util.spec_from_file_location("_catalog_validator", VALIDATOR_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def entry():
    entries = pc.load_catalog()
    matches = [e for e in entries if e.name == "hermes-persona-stickers"]
    assert len(matches) == 1, "expected exactly one catalog row for hermes-persona-stickers"
    return matches[0]


def test_persona_stickers_entry_is_not_killlisted(entry):
    assert pc.find_removed("hermes-persona-stickers", REPO_ROOT / "plugin-catalog") is None


def test_persona_stickers_entry_identity(entry):
    assert entry.repo == REPO
    assert entry.title == "Persona Stickers"
    assert entry.tier == "community"
    assert entry.category == "tools"
    assert entry.requires_hermes == ">=0.20.0"
    assert entry.version == "1.0.1"
    assert entry.readme is True  # docs render the pinned README unless an entry opts out
    assert set(entry.platforms) == {"linux", "macos", "windows"}
    assert entry.docs_url.startswith("https://")


def test_persona_stickers_pin_is_a_full_sha(entry):
    assert entry.sha == PINNED_SHA
    assert len(entry.sha) == 40 and all(c in string.hexdigits for c in entry.sha)


def test_persona_stickers_capabilities_match_the_plugin_manifest(entry):
    caps = entry.capabilities
    assert caps.provides_tools == [TOOL]
    # The review fix removed the post_llm_call hook; declaring one would be undeclared capability creep.
    assert caps.provides_hooks == []
    assert caps.provides_middleware == []
    assert caps.requires_env == []


def test_persona_stickers_description_drops_the_removed_comfyui_claim(entry):
    # 7db126a removed the optional ComfyUI SDXL forge path; the catalog must not advertise it.
    assert "comfyui" not in entry.description.lower()


def test_persona_stickers_entry_passes_the_standalone_validator():
    errors, warnings = _load_validator().validate_file(ENTRY_PATH)
    assert errors == []
    assert not any("hermes-persona-stickers" in w for w in warnings)


def test_persona_stickers_imagery_is_pinned_to_the_entry_sha(entry):
    """Imagery is optional and approval-gated; if present it must be a GitHub raw URL at the pin."""
    urls = ([entry.image] if entry.image else []) + list(entry.screenshots)
    for url in urls:
        assert url.startswith(f"https://raw.githubusercontent.com/EricBlack47/hermes-persona-stickers/{entry.sha}/")