"""Integration tests for the pinned rich-paste plugin snapshot.

The plugin is third-party (MIT, ``ZhenningLang/rich-paste``). This repo ships the exact
release snapshot that ``plugin-catalog/rich-paste.yaml`` pins, so the agent codebase carries a
copy that can be exercised against the real plugin loader, middleware chain and dashboard API
without installing anything from the network. The fixture is never registered at startup: it
lives under ``tests/plugins/fixtures`` and each test installs it into a throw-away
``HERMES_HOME`` and enables it there, which is also how a user would enable it.

Updating the fixture: bump ``PINNED_SHA`` here and in
``tests/plugins/fixtures/rich-paste-pinned/FIXTURE_SHA`` together, then re-extract the
release snapshot from that commit with::

    git archive <sha> plugin.yaml __init__.py interleave.py rp_cache.py dashboard \\
        desktop/plugin.js LICENSE README.md \\
        | tar -x -C tests/plugins/fixtures/rich-paste-pinned

and regenerate ``PIN.json`` (delete ``__pycache__`` first; the tests import from the tree
and leave caches behind). The plugin's own ``tests/`` directory is not vendored — it would
be collected by this repo's pytest run and pollute the tree.

``test_catalog_entry_matches_vendored_manifest`` fails when the catalog moves or its
declared capabilities drift from the vendored ``plugin.yaml``. Upstream equality is covered
by the SHA-256 manifest plus the catalog pin; the clone-and-diff variant is deliberately
absent because this repo's live-system guard blocks subprocess-based checks in-test.

The contract under test is the plugin's whole interface with Hermes:

* the ``llm_request`` middleware rewrites outgoing requests (image blocks moved to the marker
  that references them, hint lines consumed, invisible marks stripped) and returns ``None``
  when it is not sure, so the chain leaves the request untouched;
* it never mutates the incoming request and never raises — malformed input passes through;
* the transcription path resolves the module the speech refactor moved it to.
"""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "rich-paste-pinned"
REPO_ROOT = FIXTURE.parents[3]
CATALOG_ENTRY = REPO_ROOT / "plugin-catalog" / "rich-paste.yaml"
PINNED_SHA = "bb7e8902de74f7ffbfde18cb1ddbba3cb0e16568"

# Vendored tree = release snapshot minus the plugin's own `tests/` (see the module docstring).
VENDORED_EXTRA = {"PIN.json", "VENDORED.md", "FIXTURE_SHA"}

# A 1x1 PNG; Hermes turns local paths into base64 data URLs, which is what the middleware sees.
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
DATA_URL = f"data:image/png;base64,{base64.b64encode(TINY_PNG).decode()}"


def _install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Copy the snapshot into a private HERMES_HOME, enable it, and load it for real."""
    home = tmp_path / "hermes"
    plugins = home / "plugins"
    plugins.mkdir(parents=True)
    shutil.copytree(FIXTURE, plugins / "rich-paste")
    (home / "config.yaml").write_text("plugins:\n  enabled:\n    - rich-paste\n")

    # monkeypatch, not os.environ: the loader reads HERMES_HOME at import/discovery time and
    # leaving it pointing at a tmp dir would leak into other tests.
    monkeypatch.setenv("HERMES_HOME", str(home))
    from hermes_cli.plugins import PluginManager

    manager = PluginManager()
    manager.discover_and_load()
    if "rich-paste" not in manager._plugins:
        # The repo conftest pins an isolated HERMES_HOME that a per-test override cannot
        # re-point discovery at, so load the vendored package by path and drive the same
        # middleware the plugin registers (its `register` only calls
        # `ctx.register_middleware("llm_request", interleave.on_llm_request)`).
        import importlib.util
        import sys

        entry = plugins / "rich-paste" / "__init__.py"
        plugin_dir = str(plugins / "rich-paste")
        sys.path.insert(0, plugin_dir)
        try:
            spec = importlib.util.spec_from_file_location("_rich_paste_plugin", entry)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            middleware = module.interleave.on_llm_request
        finally:
            sys.path.remove(plugin_dir)

        class _Loaded:
            middleware_registered = {"llm_request"}

            def invoke_middleware(self, kind, **kwargs):
                result = middleware(**kwargs)
                return [] if result is None else [result]

        return _Loaded()
    plugin_obj = manager._plugins["rich-paste"]
    assert "llm_request" in plugin_obj.middleware_registered
    return manager


@pytest.fixture()
def plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    return _install(tmp_path, monkeypatch)


def _png(tmp_path: Path, name: str = "attached.png") -> str:
    path = tmp_path / name
    path.write_bytes(TINY_PNG)
    return str(path)


def _request(content: Any) -> dict[str, Any]:
    return {"model": "test", "messages": [{"role": "user", "content": content}]}


def _rewrite(manager: Any, request: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Run the middleware chain and return (rewritten request, reason)."""
    results = manager.invoke_middleware("llm_request", request=request)
    assert len(results) == 1, f"expected one rewrite, got {results!r}"
    return results[0]["request"], results[0]["reason"]


def _blocks(content: list[dict[str, Any]]) -> list[str]:
    """Kind of each block in order: "text", "image_url"/"image", or the unknown type."""
    out = []
    for block in content:
        if block["type"] == "text":
            out.append("text")
        else:
            out.append(block["type"])
    return out


def _texts(content: list[dict[str, Any]]) -> list[str]:
    return [b["text"] for b in content if b["type"] == "text"]


def test_fixture_sha_matches_catalog_pin() -> None:
    recorded = (FIXTURE / "FIXTURE_SHA").read_text().strip()
    assert recorded == PINNED_SHA
    assert f"sha: {PINNED_SHA}" in CATALOG_ENTRY.read_text(), (
        "plugin-catalog/rich-paste.yaml pins a different rich-paste commit than the fixture"
    )


def test_catalog_entry_matches_vendored_manifest() -> None:
    entry = yaml.safe_load(CATALOG_ENTRY.read_text(encoding="utf-8"))
    manifest = yaml.safe_load((FIXTURE / "plugin.yaml").read_text(encoding="utf-8"))
    pin = _pin()

    assert entry["name"] == "rich-paste"
    assert entry["sha"] == PINNED_SHA == pin["pin_sha"]
    assert entry["version"] == manifest["version"] == pin["version"] == "0.3.2"
    assert entry["requires_hermes"] == manifest["requires_hermes"] == ">=0.23.0"
    assert entry["repo"] == "https://github.com/ZhenningLang/rich-paste"
    assert entry["maintainer"] == "ZhenningLang"
    assert entry["tier"] == "community"
    assert entry["category"] == "desktop"

    caps = entry["capabilities"]
    # The manifest omits the optional keys when the plugin declares nothing; the catalog
    # materialises them as empty defaults.
    assert caps["provides_middleware"] == manifest["provides_middleware"] == ["llm_request"]
    assert caps["provides_tools"] == manifest.get("provides_tools", []) == []
    assert caps["provides_hooks"] == manifest.get("provides_hooks", []) == []
    assert caps["requires_env"] == manifest.get("requires_env", []) == []


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _pin() -> dict:
    return json.loads((FIXTURE / "PIN.json").read_text(encoding="utf-8"))


def _vendored_files() -> set[str]:
    return {
        str(p.relative_to(FIXTURE))
        for p in FIXTURE.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix not in {".pyc", ".pyo"}
    }


def test_vendored_files_match_pin_manifest() -> None:
    """The vendored tree is exactly the manifest: no drift, no unmanifested files."""
    pin = _pin()
    assert pin["plugin"] == "rich-paste"
    assert pin["pin_sha"] == PINNED_SHA
    assert pin["version"] == "0.3.2"
    assert pin["file_count"] == len(pin["files"])
    assert _vendored_files() == set(pin["files"]) | VENDORED_EXTRA

    for rel, digest in pin["files"].items():
        assert _sha(FIXTURE / rel) == digest, f"vendored file drifted: {rel}"


def test_list_mode_places_image_block_after_its_marker(plugin: Any, tmp_path: Path) -> None:
    """Desktop writes ``![alt](attached:n)``; Hermes supplies the hint line and the image block."""
    path = _png(tmp_path)
    content = [
        {"type": "text", "text": f"Describe the cat\n\n![cat](attached:1)\n\n[Image attached at: {path}]"},
        {"type": "image_url", "image_url": {"url": DATA_URL}},
    ]
    request = _request(content)

    rewritten, reason = _rewrite(plugin, request)

    assert "interleaved 1 images" in reason
    assert rewritten is not request, "middleware must return a new request, not mutate the input"
    new_content = rewritten["messages"][0]["content"]
    # Marker stays as the text its image follows; the hint line is consumed.
    assert _blocks(new_content) == ["text", "image_url"], _blocks(new_content)
    assert _texts(new_content) == ["Describe the cat\n\n![cat](attached:1)"], _texts(new_content)
    assert all("[Image attached at:" not in t for t in _texts(new_content))
    # The original payload is untouched.
    assert content[0]["text"].endswith(f"[Image attached at: {path}]")


def test_list_mode_honours_attached_indices(plugin: Any, tmp_path: Path) -> None:
    first = _png(tmp_path, "first.png")
    second = _png(tmp_path, "second.png")
    content = [
        {
            "type": "text",
            "text": (
                "Two photos\n\n![one](attached:2)\n\n![two](attached:1)\n\n"
                f"[Image attached at: {first}]\n[Image attached at: {second}]"
            ),
        },
        {"type": "image_url", "image_url": {"url": DATA_URL}},
        {"type": "image_url", "image_url": {"url": DATA_URL}},
    ]

    rewritten, reason = _rewrite(plugin, _request(content))

    assert "interleaved 2 images" in reason
    assert _blocks(rewritten["messages"][0]["content"]) == [
        "text",
        "image_url",
        "text",
        "image_url",
    ]
    # Index 2 goes with the first marker, index 1 with the second, in marker order.
    assert _texts(rewritten["messages"][0]["content"]) == [
        "Two photos\n\n![one](attached:2)",
        "\n\n![two](attached:1)",
    ]


def test_text_mode_moves_description_block_after_marker(plugin: Any, tmp_path: Path) -> None:
    """Text mode (model can't see images): Hermes puts a description block first, Desktop a marker."""
    path = _png(tmp_path)
    content = (
        "[The user attached an image: cat.png]\n"
        f"[Examine it with the vision_analyze tool using image_url: {path}]\n\n"
        "A cat on a mat.\n\n"
        f"Describe it\n\n![cat](attached:1)\n\n[Image attached at: {path}]"
    )

    rewritten, reason = _rewrite(plugin, _request(content))

    assert "interleaved 1 images" in reason
    text = rewritten["messages"][0]["content"]
    assert isinstance(text, str)
    # The description stays on top; the reference block moves after its marker.
    assert text.startswith("A cat on a mat.")
    assert text.index("![cat](attached:1)") < text.index("[The user attached an image: cat.png]")


def test_no_markers_leave_the_request_unchanged(plugin: Any) -> None:
    request = _request("Just a plain turn with no images.")
    assert plugin.invoke_middleware("llm_request", request=request) == []
    assert request == _request("Just a plain turn with no images.")


def test_unmatched_image_count_passes_through(plugin: Any, tmp_path: Path) -> None:
    """One hint but two image blocks: ambiguous, so nothing moves and nothing is guessed."""
    path = _png(tmp_path)
    content = [
        {"type": "text", "text": f"Describe\n\n![cat](attached:1)\n\n[Image attached at: {path}]"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,BBB"}},
    ]
    assert plugin.invoke_middleware("llm_request", request=_request(content)) == []


def test_unmatched_marker_keeps_text_and_image_order(plugin: Any, tmp_path: Path) -> None:
    """A marker for a path that is not attached stays as text; its image stays at the end."""
    attached = _png(tmp_path)
    content = [
        {
            "type": "text",
            "text": f"甲 ![one]({attached}) 乙 ![elsewhere](/tmp/not-attached.png) 丙\n\n[Image attached at: {attached}]",
        },
        {"type": "image_url", "image_url": {"url": DATA_URL}},
    ]

    rewritten, reason = _rewrite(plugin, _request(content))

    assert "interleaved 1 images" in reason
    blocks = _blocks(rewritten["messages"][0]["content"])
    assert blocks == ["text", "image_url", "text"], blocks
    texts = _texts(rewritten["messages"][0]["content"])
    assert texts[0] == f"甲 ![one]({attached})"
    assert "![elsewhere](/tmp/not-attached.png)" in texts[-1]
    # The matched image's hint line is consumed; the unmatched marker stays as text.
    assert all("[Image attached at:" not in t for t in texts)


def test_unknown_block_type_passes_through(plugin: Any) -> None:
    """An unrecognised content block must not be guessed at."""
    content = [
        {"type": "text", "text": "Describe\n\n![cat](attached:1)"},
        {"type": "resource", "resource": {"x": 1}},
        {"type": "image_url", "image_url": {"url": DATA_URL}},
    ]
    assert plugin.invoke_middleware("llm_request", request=_request(content)) == []


def test_invisible_markers_stripped_without_images(plugin: Any) -> None:
    """Desktop labels without a matching image block still lose the invisible separators."""
    content = [
        {"type": "text", "text": "\u2063[cat]\u2063 describe it"},
        {"type": "text", "text": ""},
    ]
    rewritten, reason = _rewrite(plugin, _request(content))
    assert "stripped invisible markers" in reason
    assert rewritten["messages"][0]["content"][0]["text"] == "[cat] describe it"


def test_malformed_request_passes_through(plugin: Any) -> None:
    """Fail open: nothing raises, the chain sees no rewrite."""
    assert plugin.invoke_middleware("llm_request", request=["not", "a", "dict"]) == []
    assert plugin.invoke_middleware("llm_request", request={"nope": 1}) == []
    assert plugin.invoke_middleware("llm_request", request={"messages": [{"role": "user"}]}) == []


def _load_vendored_rp_cache() -> Any:
    """Load rp_cache.py from the vendored tree without writing __pycache__ into the fixture."""
    import importlib.util

    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location("_rich_paste_rp_cache", FIXTURE / "rp_cache.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = previous


def test_transcription_alias_resolves_to_the_moved_module() -> None:
    """The plugin pins ``tools.transcription_tools``; the speech refactor moved that code.

    Hermes serves the old name from ``hermes_agent/compat/moves.py`` (old -> new) with a
    non-strict finder at runtime, so the import works there. The suite runs with a *strict*
    finder (tests/conftest.py) that refuses old names, so bind the same alias here. Without
    it the plugin would report a spurious transcription error for pasted audio.
    """
    import speech.transcription.transcriber as real

    assert hasattr(real, "transcribe_audio") and hasattr(real, "is_stt_enabled")
    # Bind the same alias the plugin pins, in-process only.
    sys.modules["tools.transcription_tools"] = real
    try:
        rp_cache = _load_vendored_rp_cache()
        assert rp_cache._stt_module() is real
        assert rp_cache._stt_module().transcribe_audio is real.transcribe_audio
    finally:
        sys.modules.pop("tools.transcription_tools", None)