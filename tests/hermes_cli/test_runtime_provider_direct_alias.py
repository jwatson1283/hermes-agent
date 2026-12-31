"""Regression tests for the bare-custom direct-alias rung honoring ``model.api_mode`` (#180500).

The direct-alias rung resolved a ``model_aliases:`` entry on ``chat_completions`` because it
passed a hardcoded ``None`` into ``_custom_runtime``, which fell back to URL detection; that
detection only knows a handful of hosts, so a loopback/Anthropic-compatible endpoint (LiteLLM,
Radiance) got the wrong wire.  The pool branch had the same gap.

These tests drive the real resolver with a stubbed runtime provider module: they assert the
``api_mode`` handed to the runtime, not just that a runtime came back.
"""

from __future__ import annotations

import pytest

import hermes_cli.runtime_provider as rp
import hermes_cli.runtime_provider_custom as rpc
import hermes_cli.model_switch as ms

LOOPBACK = "http://127.0.0.1:8080/v1"
OTHER_LOOPBACK = "http://127.0.0.1:8081/v1"


class _FakeRP:
    """Runtime-provider module stand-in: records the pool override and returns a runtime dict."""

    def __init__(
        self, model_cfg: dict, pool: dict | None = None, detected: str = "chat_completions"
    ):
        self.model_cfg = model_cfg
        self.pool = pool
        self.detected = detected
        self.pool_override = "unset"

    def has_usable_secret(self, value: str) -> bool:
        return bool(value)

    def _get_model_config(self) -> dict:
        return self.model_cfg

    def _configured_api_mode(self, provider: str, model_cfg: dict) -> str | None:
        return rp._configured_api_mode(provider, model_cfg)

    def _try_resolve_from_custom_pool(
        self, base_url: str, label: str, api_mode_override=None, provider_name=None
    ) -> dict | None:
        self.pool_override = api_mode_override
        if self.pool is None:
            return None
        return {
            "api_key": "pool-key",
            "base_url": base_url,
            "api_mode": api_mode_override or self.detected,
        }

    def _host_gated_env_key_candidates(self, base_url: str, ollama: bool = False) -> list[str]:
        return []

    def _detect_api_mode_for_url(self, base_url: str) -> str:
        return self.detected

    def _runtime(self, provider: str, api_mode: str, base_url: str, api_key: str, **extra) -> dict:
        return {"api_mode": api_mode, "base_url": base_url, "api_key": api_key, **extra}


@pytest.fixture
def fake_rp(monkeypatch):
    """Install a fake runtime provider module for the direct-alias rung."""

    def install(
        model_cfg: dict | None = None, pool: dict | None = None, detected: str = "chat_completions"
    ) -> _FakeRP:
        fake = _FakeRP(model_cfg or {}, pool, detected)
        monkeypatch.setattr(rpc, "_rp", lambda: fake)
        monkeypatch.setattr(rpc, "_owning_entry_credential", lambda rp_, base_url: (False, ""))
        return fake

    return install


def _resolve(fake: _FakeRP, base_url: str = LOOPBACK) -> dict:
    return rpc._resolve_direct_alias_runtime("custom", None, base_url)


# ---------------------------------------------------------------------------
# Rung: the configured api_mode reaches the runtime, with and without a pool row
# ---------------------------------------------------------------------------


class TestDirectAliasApiMode:
    def test_honors_configured_api_mode_without_pool(self, fake_rp):
        """The reported regression: loopback Anthropic-compatible endpoint, no pool row."""
        fake = fake_rp(
            {"provider": "custom", "api_mode": "anthropic_messages", "base_url": LOOPBACK}
        )
        result = _resolve(fake)
        assert result["api_mode"] == "anthropic_messages"

    def test_honors_configured_api_mode_with_pool_row(self, fake_rp):
        """A pool row owning the URL used to fall through to URL detection before the fix."""
        fake = fake_rp(
            {"provider": "custom", "api_mode": "anthropic_messages"}, pool={"api_key": "sk-pool"}
        )
        result = _resolve(fake)
        assert fake.pool_override == "anthropic_messages"
        assert result["api_mode"] == "anthropic_messages"

    def test_invalid_api_mode_falls_back_to_url_detection(self, fake_rp):
        """An unvalidated mode must not become the wire; it falls back, it does not leak."""
        fake = fake_rp({"provider": "custom", "api_mode": "bogus"})
        result = _resolve(fake)
        assert fake.pool_override is None
        assert result["api_mode"] == "chat_completions"

    def test_api_mode_recorded_for_another_provider_is_declined(self, fake_rp):
        """The provider guard: a mode recorded for openai must not be applied to a custom alias."""
        fake = fake_rp({"provider": "openai", "api_mode": "anthropic_messages"})
        result = _resolve(fake)
        assert fake.pool_override is None
        assert result["api_mode"] == "chat_completions"

    def test_chat_completions_still_honored(self, fake_rp):
        """An explicit chat_completions is explicit and must not be upgraded."""
        fake = fake_rp({"provider": "custom", "api_mode": "chat_completions"})
        result = _resolve(fake)
        assert result["api_mode"] == "chat_completions"


# ---------------------------------------------------------------------------
# /model switch path: the endpoint application must not drop the configured mode
# ---------------------------------------------------------------------------


def _switch_to_direct_alias(monkeypatch, cfg, alias: str):
    """Run ``/model <alias>`` and return the switch result."""
    monkeypatch.setattr("hermes_cli.config.load_config", lambda *a, **k: cfg)
    monkeypatch.setattr("hermes_cli.runtime_provider.load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(
        "hermes_cli.models_validate.validate_requested_model",
        lambda *a, **k: {"accepted": True, "persist": True, "recognized": True, "message": ""},
    )
    monkeypatch.setattr(ms, "DIRECT_ALIASES", {})
    return ms.switch_model(
        raw_input=alias,
        current_provider="custom",
        current_model="local-model",
        current_base_url=LOOPBACK,
        current_api_key="sk-current",
    )


class TestModelSwitchDirectAliasApiMode:
    def test_switch_to_direct_alias_honors_configured_api_mode(self, monkeypatch):
        """``/model <alias>`` applies the endpoint and must keep anthropic_messages (#180500)."""
        cfg = {
            "model": {
                "default": "local-model",
                "provider": "custom",
                "base_url": LOOPBACK,
                "api_mode": "anthropic_messages",
            },
            "model_aliases": {
                "theta": {"model": "claude-x", "provider": "custom", "base_url": OTHER_LOOPBACK},
            },
        }
        result = _switch_to_direct_alias(monkeypatch, cfg, "theta")
        assert result.success, result.error_message
        assert result.api_mode == "anthropic_messages"
