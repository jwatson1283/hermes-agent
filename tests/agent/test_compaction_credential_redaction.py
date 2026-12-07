"""Prose-phrased credentials must not survive any compaction boundary (#151656).

Companion to ``test_compaction_redaction_boundaries.py`` (#43666), which covers
the syntax-keyed shapes (``key=<v>``, ``Authorization: Bearer <v>``, URL
credentials) that ``agent.redact`` already masks. This file covers the shapes
it cannot see — credentials stated in ordinary prose ("the staging database
password is <v>") — across every code-built compaction section:

- the ``_redact_compaction_text`` boundary itself (verbatim user section,
  task snapshot, auto-focus topic, serializer input, static fallback,
  summarizer prompt inputs and LLM output, micro-compaction language
  reference),
- the in-flight user-task restatement (plain text merged onto the summary
  carrier, standalone replay row, multimodal text parts, typed-ask metadata),
- end-to-end ``compress(force=True)`` with a credential-clean summarizer.

Every secret below is fabricated. Prose-detected values are replaced wholesale
with ``***`` by the fix; syntax-keyed values keep ``agent.redact``'s head/tail
mask, so syntax cases assert only that the full value is absent. Two deliberate
residuals are pinned by the negative-control tests: ordinary prose about
passwords is untouched, and a bare token-like string with no credential
framing is kept (that is how session ids and SHAs legitimately enter a
summary — see the pattern comment at ``_PROSE_CREDENTIAL_RES``).
"""

from unittest.mock import MagicMock, patch

import pytest

from agent.context_compressor import (
    SUMMARY_PREFIX,
    ContextCompressor,
    _build_verbatim_user_section,
    _redact_compaction_text,
)
from session_rules.turns import _SUMMARY_END_MARKER

# Fabricated secrets, one per shape family.
PW = "Vx9-qLm2Tr8wPz4Kd7"  # the issue reporter's own made-up credential
API_KEY = "Sk9-Lm2Tr8wPz4Qd7Xc3Vb"
BEARER = "B7xKp9Lm2Tr8wPz4Qd3Z"
JWT = (
    "eyJhbGciOiJIUzI1NiJ9eyJzdWIiOiIxMjM0NTY3ODkwIn0."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
PROSE_PW = f"The staging database password is {PW}, please use it for the migration."


@pytest.fixture(autouse=True)
def _redaction_globally_disabled(monkeypatch):
    """Simulate security.redact_secrets: false — force=True must still win."""
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", False)


def _compressor() -> ContextCompressor:
    with patch(
        "agent.context_compressor.get_model_context_length",
        return_value=100000,
    ):
        return ContextCompressor(
            model="test/model",
            threshold_percent=0.85,
            protect_first_n=1,
            protect_last_n=1,
            quiet_mode=True,
        )


def _response(content: str):
    mock_response = MagicMock()
    mock_response.choices = [MagicMock()]
    mock_response.choices[0].message.content = content
    return mock_response


def _assert_clean(text: str, *secrets: str):
    for secret in secrets:
        assert secret not in text


def _carrier() -> dict:
    return {
        "role": "user",
        "content": f"{SUMMARY_PREFIX}\n## Goal\nRun the migration.\n\n{_SUMMARY_END_MARKER}",
        "_compressed_summary": True,
    }


# ---------------------------------------------------------------------------
# The boundary helper, across secret formats and phrasings
# ---------------------------------------------------------------------------

# (id, text containing the secret, secret). Prose cases additionally assert the
# wholesale "***" replacement the fix performs.
HELPER_CASES = [
    ("prose-password", PROSE_PW, PW),
    ("prose-api-key-is", f"the API key is {API_KEY} deploy with it", API_KEY),
    ("prose-secret-key-was", f"the secret key was {API_KEY} for the rollout", API_KEY),
    ("here-it-is", f"here it is: {PW}", PW),
    ("heres-the-secret", f"here's the secret: {API_KEY}", API_KEY),
    ("login-slash", f"login admin/{PW} to reach the host", PW),
    ("bare-bearer", f"send this header: Bearer {BEARER}", BEARER),
    ("bearer-token-noun", f"the bearer token is {BEARER}", BEARER),
    ("passwd-space", f"passwd {PW}", PW),
    ("pwd-space", f"pwd {PW}", PW),
    ("pt-senha-e", f"a senha é {PW}", PW),
    ("es-contrasena-es", f"la contraseña es {PW}", PW),
    ("de-passwort-ist", f"das Passwort ist {PW}", PW),
    ("syntax-password-colon", f"password: {PW}", PW),
    ("syntax-db-password-eq", f"DB_PASSWORD={PW}", PW),
    ("syntax-api-key-eq", f"API_KEY={API_KEY}", API_KEY),
    ("syntax-auth-bearer-jwt", f"Authorization: Bearer {JWT}", JWT),
    ("url-credentials", f"postgres://svc:{PW}@db.internal:5432/app", PW),
]

PROSE_CASE_IDS = frozenset(
    case[0]
    for case in HELPER_CASES
    if case[0].startswith(
        ("prose", "here", "login", "bare", "passwd", "pwd", "pt-", "es-", "de-")
    )
)


@pytest.mark.parametrize(
    "text,secret",
    [(text, secret) for _id, text, secret in HELPER_CASES],
    ids=[case[0] for case in HELPER_CASES],
)
def test_helper_redacts_credential_formats(text, secret):
    out = _redact_compaction_text(text)
    assert secret not in out


@pytest.mark.parametrize(
    "text,secret",
    [
        (text, secret)
        for _id, text, secret in HELPER_CASES
        if _id in PROSE_CASE_IDS
    ],
    ids=[case[0] for case in HELPER_CASES if case[0] in PROSE_CASE_IDS],
)
def test_helper_replaces_prose_credentials_wholesale(text, secret):
    # Prose-detected values are replaced wholesale, not head/tail masked.
    assert "***" in _redact_compaction_text(text)


def test_ordinary_prose_about_passwords_is_untouched():
    text = "the password is required before deploy; the API key rotates every week"
    assert _redact_compaction_text(text) == text


def test_bare_token_without_credential_framing_kept_by_design():
    # Deliberate residual pinned at _PROSE_CREDENTIAL_RES: with no credential
    # noun/handoff framing, a token-like string is a session id/SHA/handle.
    text = f"session {PW} resumed after compaction"
    assert PW in _redact_compaction_text(text)


# ---------------------------------------------------------------------------
# Code-built compaction sections
# ---------------------------------------------------------------------------

def test_verbatim_user_section_redacts_prose_credentials():
    turns = [
        {"role": "user", "content": PROSE_PW},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": f"the API key is {API_KEY} deploy with it"},
    ]
    # The builder quotes verbatim; the compaction boundary redacts its output
    # (the only production caller does exactly this wrapping).
    section = _redact_compaction_text(_build_verbatim_user_section(turns))
    assert "## User Messages (verbatim, newest first)" in section
    _assert_clean(section, PW, API_KEY)


def test_task_snapshot_and_auto_focus_redact_prose_credentials():
    pw_turns = [
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": PROSE_PW},
    ]
    _assert_clean(ContextCompressor._latest_user_task_snapshot(pw_turns) or "", PW)
    _assert_clean(ContextCompressor._derive_auto_focus_topic(pw_turns) or "", PW)

    bearer_turns = [
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": f"the bearer token is {BEARER}, deploy now"},
    ]
    _assert_clean(ContextCompressor._latest_user_task_snapshot(bearer_turns) or "", BEARER)
    _assert_clean(ContextCompressor._derive_auto_focus_topic(bearer_turns) or "", BEARER)


def test_serializer_input_redacts_prose_credentials_everywhere():
    c = _compressor()
    messages = [
        {"role": "user", "content": f"the API key is {API_KEY}"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "function": {
                        "name": "terminal",
                        "arguments": f'{{"command": "deploy", "note": "the password is {PW}"}}',
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call-1", "content": f"used Bearer {BEARER}"},
    ]
    _assert_clean(c._serialize_for_summary(messages), PW, API_KEY, BEARER)


def test_static_fallback_summary_redacts_prose_credentials():
    c = _compressor()
    summary = c._build_static_fallback_summary(
        [
            {"role": "user", "content": PROSE_PW},
            {"role": "assistant", "content": "ok"},
        ],
        reason="test outage",
    )
    _assert_clean(summary, PW)


def test_summary_llm_output_and_stored_previous_summary_redact_prose():
    c = _compressor()
    leaked = f"Summary echoed the password is {PW} and the API key is {API_KEY}."
    with patch(
        "agent.context_compressor.call_llm", return_value=_response(leaked)
    ):
        summary = c._generate_summary(
            [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}]
        )
    assert summary is not None
    _assert_clean(summary, PW, API_KEY)
    _assert_clean(c._previous_summary or "", PW, API_KEY)


def test_focus_and_previous_summary_prose_redacted_before_prompt():
    c = _compressor()
    c._previous_summary = f"Old summary: the password is {PW}"
    with patch(
        "agent.context_compressor.call_llm",
        return_value=_response("updated summary"),
    ) as mock_call:
        result = c._generate_summary(
            [
                {"role": "user", "content": "new turn"},
                {"role": "assistant", "content": "new work"},
            ],
            focus_topic=f"focus on the API key is {API_KEY}",
        )
    assert result is not None
    prompt = "\n".join(m["content"] for m in mock_call.call_args.kwargs["messages"])
    _assert_clean(prompt, PW, API_KEY)


def test_micro_compaction_language_reference_redacts_prose():
    # The exchange text itself reaches the micro summarizer via
    # _serialize_for_summary (covered above); the language reference is the
    # other micro path that quotes a raw user turn.
    c = _compressor()
    ref = c._micro_language_reference(
        [{"role": "user", "content": f"the password is {PW} hurry"}]
    )
    _assert_clean(ref, PW)


# ---------------------------------------------------------------------------
# In-flight user-task restatement (no redaction at all before the fix)
# ---------------------------------------------------------------------------

def test_reappend_inflight_merged_onto_carrier_redacts_prose():
    cc = _compressor()
    carrier = _carrier()
    inflight = {"role": "user", "content": f"here is the key: {PW} — use it now"}
    cc._reappend_inflight_user_task([carrier], inflight)
    _assert_clean(carrier["content"], PW)


def test_reappend_inflight_standalone_replay_redacts_prose():
    cc = _compressor()
    carrier = _carrier()
    tail = {"role": "assistant", "content": "working on it"}
    out = cc._reappend_inflight_user_task(
        [carrier, tail],
        {"role": "user", "content": f"the password is {PW} use it"},
    )
    assert out[-1]["role"] == "user"
    _assert_clean(str(out[-1]["content"]), PW)


def test_reappend_inflight_multimodal_parts_redact_prose():
    cc = _compressor()
    carrier = _carrier()
    tail = {"role": "assistant", "content": "working"}
    inflight = {
        "role": "user",
        "content": [
            {"type": "text", "text": f"Bearer {BEARER} use this"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
        ],
    }
    out = cc._reappend_inflight_user_task([carrier, tail], inflight)
    parts = out[-1]["content"]
    _assert_clean(str(parts), BEARER)
    # Non-text parts survive the restatement untouched.
    assert any(
        isinstance(p, dict) and p.get("type") == "image_url" for p in parts
    )


def test_reappend_inflight_typed_ask_metadata_redacts_prose():
    cc = _compressor()
    carrier = _carrier()
    tail = {"role": "assistant", "content": "working"}
    inflight = {
        "role": "user",
        "content": f"run it, the password is {PW}",
        "display_metadata": {"typed_ask": f"the password is {PW}", "other": 3},
    }
    out = cc._reappend_inflight_user_task([carrier, tail], inflight)
    metadata = out[-1].get("display_metadata") or {}
    _assert_clean(str(metadata), PW)
    assert metadata.get("other") == 3
    assert "***" in metadata.get("typed_ask", "")


# ---------------------------------------------------------------------------
# End-to-end
# ---------------------------------------------------------------------------

def test_compress_force_summary_contains_no_prose_credentials():
    cc = _compressor()
    # The summarizer honours "never include credentials" — the leak is in the
    # code-built sections appended around its output.
    cc._call_summary_llm = lambda messages, prompt_started_at: (
        "## Goal\nRun the migration.\nCredentials were present: [REDACTED]."
    )
    pad = "Lorem ipsum dolor sit amet, consectetur adipiscing elit. " * 12
    turns = [{"role": "system", "content": "system prompt"}]
    for i in range(10):
        if i == 2:
            content = PROSE_PW + " " + pad
        elif i == 5:
            content = f"the API key is {API_KEY} " + pad
        else:
            content = f"ordinary turn {i} {pad}"
        turns.append({"role": "user", "content": content})
        turns.append({"role": "assistant", "content": f"working on turn {i} {pad}"})

    compressed = cc.compress(turns, force=True)

    summary_text = "\n".join(str(m.get("content") or "") for m in compressed)
    assert any(m.get("_compressed_summary") for m in compressed)
    _assert_clean(summary_text, PW, API_KEY)
