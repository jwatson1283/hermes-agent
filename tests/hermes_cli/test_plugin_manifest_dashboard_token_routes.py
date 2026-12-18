"""Manifest-declared dashboard token routes: parsing, validation, and load-time binding.

Covers the new ``dashboard.token_routes`` manifest field, legacy unbound routes, and the rule that a
bound route must resolve to the provider registered by the same plugin (PR #151760).
"""

import json
from pathlib import Path
from typing import cast

import pytest

from hermes_cli.plugins_context import PluginContext

from hermes_cli.plugins_manifest import (
    parse_dashboard_token_routes,
    parse_manifest_file,
    validate_dashboard_token_route,
)
from hermes_cli.plugins_loader import ManifestRouteError, PluginLoaderMixin
from hermes_cli.dashboard_auth.token_auth import is_token_route, register_token_route, clear_token_routes

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "hermes_cli/schemas/plugin_manifest_dashboard.schema.json"


def _write_plugin(tmp_path: Path, yaml_text: str):
    plugin_dir = tmp_path / "demo"
    plugin_dir.mkdir(exist_ok=True)
    manifest_file = plugin_dir / "plugin.yaml"
    manifest_file.write_text(yaml_text, encoding="utf-8")
    return parse_manifest_file(manifest_file, plugin_dir, "user", "demo")


def _manifest_with(routes):
    from hermes_cli.plugins_manifest import PluginManifest

    return PluginManifest(name="demo", key="demo", dashboard_token_routes=tuple(routes))


class _RegistrarCtx:
    def __init__(self, accept=True):
        self.accept = accept
        self.calls = []

    def register_dashboard_token_route(self, path, *, provider, required_scopes=()):
        if not self.accept:
            return None
        self.calls.append((path, provider, tuple(required_scopes)))
        return object()


@pytest.fixture(autouse=True)
def _clean_token_routes():
    clear_token_routes()
    yield
    clear_token_routes()


# ── parsing / validation ───────────────────────────────────────────────────────


def test_bound_and_unbound_routes_normalize_with_defaults():
    routes, problems = parse_dashboard_token_routes(
        [
            {"path": "/api/plugins/demo/a", "provider": "demo.provider_1"},
            {"path": "/api/plugins/demo/b"},
        ]
    )
    assert problems == []
    assert routes[0] == {
        "path": "/api/plugins/demo/a",
        "provider": "demo.provider_1",
        "required_scopes": (),
    }
    assert routes[1] == {
        "path": "/api/plugins/demo/b",
        "provider": None,
        "required_scopes": (),
    }


def test_scopes_preserve_order_and_drop_duplicates():
    routes, problems = parse_dashboard_token_routes(
        [{"path": "/a", "provider": "p", "required_scopes": ["b", "a", "b"]}]
    )
    assert problems == []
    assert routes[0]["required_scopes"] == ("b", "a")


def test_empty_scopes_and_null_provider_are_accepted():
    routes, problems = parse_dashboard_token_routes(
        [{"path": "/a", "provider": None, "required_scopes": []}]
    )
    assert problems == []
    assert routes[0]["provider"] is None
    assert routes[0]["required_scopes"] == ()


@pytest.mark.parametrize(
    "entry, fragment",
    [
        ({"path": "api/a"}, "must start with '/'"),
        ({"path": "/a/*"}, "may not contain"),
        ({"path": "/a/../b"}, "'.' or '..'"),
        ({"path": "/a/./b"}, "'.' or '..'"),
        ({"path": "/a/"}, "must not end with '/'"),
        ({"path": "/a?x=1"}, "may not contain"),
        ({"path": "/a#f"}, "may not contain"),
        ({"path": "/a\\b"}, "may not contain"),
        ({"path": ""}, "non-empty string"),
        ({"path": "/a", "provider": "bad provider"}, "provider"),
        ({"path": "/a", "provider": "/p"}, "provider"),
        ({"path": "/a", "provider": ""}, "provider"),
        ({"path": "/a", "required_scopes": "b"}, "must be a list"),
        ({"path": "/a", "required_scopes": [""]}, "non-empty string"),
        ({"path": "/a", "unexpected": 1}, "unknown key"),
        ("/a", "expected a mapping"),
        (None, "expected a mapping"),
    ],
)
def test_invalid_entries_are_rejected_with_index_and_field(entry, fragment):
    route, problem = validate_dashboard_token_route(entry, 2)
    assert route is None
    assert problem is not None
    assert "dashboard.token_routes[2]" in problem
    assert fragment in problem


def test_duplicate_path_is_reported_and_first_wins():
    routes, problems = parse_dashboard_token_routes(
        [{"path": "/a"}, {"path": "/a"}]
    )
    assert [route["path"] for route in routes] == ["/a"]
    assert len(problems) == 1
    assert "duplicate path" in problems[0]


def test_non_list_is_a_problem():
    routes, problems = parse_dashboard_token_routes("nope")
    assert routes == []
    assert problems == ["dashboard.token_routes must be a list of route mappings"]


def test_missing_dashboard_is_empty_and_old_manifests_still_parse(tmp_path):
    manifest = _write_plugin(
        tmp_path,
        "name: demo\nversion: 1.0.0\ndescription: old plugin\n",
    )
    assert manifest is not None
    assert manifest.dashboard_token_routes == ()


def test_manifest_declares_routes(tmp_path):
    manifest = _write_plugin(
        tmp_path,
        """
name: demo
version: 1.0.0
description: demo plugin
dashboard:
  token_routes:
    - path: /api/plugins/demo/items
      provider: demo-items
      required_scopes: [demo.read]
    - path: /api/plugins/demo/legacy
""",
    )
    assert manifest is not None
    assert manifest.dashboard_token_routes == (
        {"path": "/api/plugins/demo/items", "provider": "demo-items", "required_scopes": ("demo.read",)},
        {"path": "/api/plugins/demo/legacy", "provider": None, "required_scopes": ()},
    )


def test_invalid_entry_is_dropped_but_valid_ones_survive(tmp_path):
    manifest = _write_plugin(
        tmp_path,
        """
name: demo
version: 1.0.0
description: demo plugin
dashboard:
  token_routes:
    - path: /api/plugins/demo/ok
      provider: demo-ok
    - path: relative
      provider: demo-ok
""",
    )
    assert manifest is not None
    assert [route["path"] for route in manifest.dashboard_token_routes] == ["/api/plugins/demo/ok"]


# ── schema document ────────────────────────────────────────────────────────────


def test_schema_is_valid_json_and_agrees_with_python_on_rejected_paths():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert schema["$schema"].endswith("2020-12/schema")
    assert schema["$defs"]["tokenRoute"]["required"] == ["path"]

    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(schema)

    valid_dashboard = {"token_routes": [{"path": "/api/plugins/demo/a", "provider": "demo.a"}]}
    validator.validate(valid_dashboard)
    validator.validate({"token_routes": [{"path": "/"}]})

    invalid_dashboards = [
        {"token_routes": [{"path": "api/a"}]},
        {"token_routes": [{"path": "/a/"}]},
        {"token_routes": [{"path": "/a/../b"}]},
        {"token_routes": [{"path": "/a", "provider": "bad provider"}]},
        {"token_routes": [{"path": "/a", "required_scopes": "b"}]},
        {"token_routes": [{"path": "/a", "extra": 1}]},
        {"token_routes": "nope"},
    ]
    for dashboard in invalid_dashboards:
        with pytest.raises(jsonschema.ValidationError):
            validator.validate(dashboard)
        _, problems = parse_dashboard_token_routes(dashboard.get("token_routes"))
        assert problems, f"schema rejected {dashboard!r} but the Python parser accepted it"


# ── load-time binding ──────────────────────────────────────────────────────────


def test_bound_route_goes_through_ctx_and_unbound_uses_legacy():
    ctx = _RegistrarCtx()
    manager = object.__new__(PluginLoaderMixin)
    manifest = _manifest_with(
        [
            {"path": "/api/plugins/demo/a", "provider": "demo-a", "required_scopes": ("demo.read",)},
            {"path": "/api/plugins/demo/b", "provider": None, "required_scopes": ()},
        ]
    )
    manager._apply_manifest_token_routes(cast(PluginContext, ctx), manifest)
    assert ctx.calls == [("/api/plugins/demo/a", "demo-a", ("demo.read",))]
    assert is_token_route("/api/plugins/demo/b")


def test_refused_bound_route_fails_the_load_without_falling_back_to_unbound():
    ctx = _RegistrarCtx(accept=False)
    manager = object.__new__(PluginLoaderMixin)
    manifest = _manifest_with([{"path": "/api/plugins/demo/a", "provider": "demo-a"}])
    with pytest.raises(ManifestRouteError) as excinfo:
        manager._apply_manifest_token_routes(cast(PluginContext, ctx), manifest)
    assert "demo-a" in str(excinfo.value)
    assert "not registered by this plugin" in str(excinfo.value)
    assert not is_token_route("/api/plugins/demo/a")


def test_bound_route_without_the_runtime_api_fails_loudly():
    class LegacyCtx:
        pass

    manager = object.__new__(PluginLoaderMixin)
    manifest = _manifest_with([{"path": "/api/plugins/demo/a", "provider": "demo-a"}])
    with pytest.raises(ManifestRouteError) as excinfo:
        manager._apply_manifest_token_routes(LegacyCtx(), manifest)
    assert "no ctx.register_dashboard_token_route" in str(excinfo.value)


def test_no_declared_routes_does_nothing():
    manager = object.__new__(PluginLoaderMixin)
    ctx = _RegistrarCtx()
    manager._apply_manifest_token_routes(ctx, _manifest_with([]))
    assert ctx.calls == []
    assert not is_token_route("/api/plugins/demo/a")