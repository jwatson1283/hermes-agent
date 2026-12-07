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

import copy
import json
from contextlib import nullcontext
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


# ---------------------------------------------------------------------------
# Review rework (#151656, t_14ed3c29): gate drift, micro output, in-place
# mutation, short passwords, timestamp corruption. Every case below was
# measured against dc3b25f2e7 first — P1/P3/P4/P5 fail there, P2 leaks there.
# ---------------------------------------------------------------------------

# P1 — every credential-noun form the patterns are built from must pass the
# gate prefilter. passphrase/passcode/mot-de-passe were missing from the
# hand-written gate copy and silently inert (review P1, blocking).
NOUN_FORMS = [
    "password", "passwd", "passphrase", "passcode", "pwd",
    "credential", "credentials", "secret", "secret key",
    "api key", "access key", "private key",
    "auth token", "authentication token", "access token", "bearer token",
    "token", "key", "senha", "contraseña", "contrasena", "passwort",
    "mot de passe",
]


@pytest.mark.parametrize("alt", NOUN_FORMS)
def test_gate_covers_every_credential_noun(alt):
    assert _redact_compaction_text(f"the {alt} is {PW}") == f"the {alt} is ***"


def test_french_mot_de_passe_est_redacted():
    # The FR case from t_ab93692c: same gate-drift root cause as P1.
    assert _redact_compaction_text(f"le mot de passe est {PW}") == "le mot de passe est ***"


def test_noun_forms_match_noun_vocabulary():
    # Guards the parametrize list against the source vocabulary going stale.
    import re

    from agent.context_compressor import _PROSE_CREDENTIAL_NOUN

    for alt in NOUN_FORMS:
        assert re.search(_PROSE_CREDENTIAL_NOUN, alt, re.IGNORECASE), alt


def test_gate_regex_derived_from_noun_vocabulary():
    # Anti-drift lock: the gate must be built from _PROSE_CREDENTIAL_NOUN,
    # not a second hand-maintained copy (the P1 bug).
    from agent.context_compressor import (
        _PROSE_CREDENTIAL_GATE_RE,
        _PROSE_CREDENTIAL_NOUN,
    )

    assert _PROSE_CREDENTIAL_NOUN in _PROSE_CREDENTIAL_GATE_RE.pattern
    for alt in NOUN_FORMS:
        assert _PROSE_CREDENTIAL_GATE_RE.search(alt), alt


# P2 — micro-compaction LLM output crosses the same persistence boundary as
# batch output and must be redacted before it is stored/rendered (review P2).
def test_micro_summarize_one_redacts_llm_output():
    c = _compressor()
    echoed = f"## Summary\nThe user's staging database password is {PW}"
    with (
        patch("agent.auxiliary_client.call_llm", return_value=_response(echoed)),
        patch("agent.auxiliary_client.aux_interrupt_protection", return_value=nullcontext()),
    ):
        out = c._micro_summarize_one("an absorbed exchange")
    assert out is not None
    # Storage site is `self._micro_compact_rolling_summary = updated_summary`
    # (micro_compaction.py) and the marker renders from it — assert both clean.
    c._micro_compact_rolling_summary = out
    marker = c._render_micro_marker_content(c._micro_compact_rolling_summary)
    _assert_clean(out, PW)
    _assert_clean(marker, PW)
    assert "***" in out


# P3 — the standalone replay must not mutate the caller's live in-flight row:
# _fresh_compaction_message_copy is shallow, so part dicts and the
# display_metadata dict are shared until copied (review P3).
def test_reappend_inflight_does_not_mutate_source_row():
    cc = _compressor()
    carrier = _carrier()
    tail = {"role": "assistant", "content": "working"}
    inflight = {
        "role": "user",
        "content": [
            {"type": "text", "text": f"Bearer {BEARER} use this"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
        ],
        "display_metadata": {"typed_ask": f"the password is {PW}", "other": 3},
    }
    before = json.dumps(inflight, sort_keys=True, default=str)
    snapshot = copy.deepcopy(inflight)

    out = cc._reappend_inflight_user_task([carrier, tail], inflight)

    # Byte-identical after the call...
    assert inflight == snapshot
    assert json.dumps(inflight, sort_keys=True, default=str) == before
    # ...while the replay row itself is still redacted.
    replay = out[-1]
    _assert_clean(str(replay.get("content")), BEARER)
    _assert_clean(str(replay.get("display_metadata")), PW)
    assert "***" in str(replay.get("display_metadata"))


# P4 — 8-11 char human passwords with digit+upper+symbol must redact;
# the 12-char floor remains for two-class values (review P4).
@pytest.mark.parametrize("value", ["P@ssw0rd99", "Tr0ub4dor&3", "Abc123!x"])
def test_short_three_class_passwords_redacted(value):
    assert _redact_compaction_text(f"the password is {value}") == "the password is ***"


def test_lowercase_only_passphrase_documented_residual():
    # Deliberate residual (P4 decision): lowercase-only, no digit — kept.
    text = "the password is correcthorsebatterystaple"
    assert _redact_compaction_text(text) == text


def test_seven_char_value_below_floor_kept():
    # Below the 8-char three-class floor: ordinary short prose stays intact.
    text = "the password is Abc12!x"
    assert _redact_compaction_text(text) == text


# P5 — copula/separator handling must never corrupt timestamps (review P5):
# "expires" must not donate its "es" tail as a copula, and a date value
# followed by ":" must never be partially masked.
@pytest.mark.parametrize(
    "text",
    [
        "the token expires 2026-12-06T20:00:00Z and must be renewed",
        "the key metric was 2026-12-06T20:00 latency",
        "the password policy is 2026-12-06T20:00 enforced",
    ],
)
def test_timestamps_after_copulas_unchanged(text):
    assert _redact_compaction_text(text) == text


# ---------------------------------------------------------------------------
# Residuals L1/L2 (t_690bbee9, REVIEW-151656.md): nested display_metadata
# values and $-prefixed bcrypt hashes. Measured red on 61b70aa99e: the
# nested pin/API-key note survived into the replay row verbatim, and the
# bcrypt values below passed _redact_compaction_text untouched.
# ---------------------------------------------------------------------------

BCRYPT = "$2b$12$N9qo8uLOickgx2ZMRZoMyeIjZAgcfl7p92ldGxad68LJZdL17lhWy"
# Same 60-char shape, tail carrying "/" and "." from the bcrypt alphabet —
# the path-like rejection must not exempt it back out.
BCRYPT_SLASH_DOT = "$2b$12$KIXQabc/def.ghijklmnopqrstuvwxYZ0123456789ABCDE1fghij"


@pytest.mark.parametrize("value", [BCRYPT, BCRYPT_SLASH_DOT])
def test_bcrypt_hash_after_credential_noun_redacted(value):
    # L2: the blanket "$"-prefix skip protected shell variables but also
    # exempted bcrypt digests; only ${...}/$(...) are expansions now.
    assert len(value) == 60
    assert _redact_compaction_text(f"the password is {value} for staging") == (
        "the password is *** for staging"
    )
    assert _redact_compaction_text(f"the password hash is {value}") == (
        "the password hash is ***"
    )


@pytest.mark.parametrize(
    "text",
    [
        "the password is ${API_KEY} in the shell",
        "the password is $(get-secret) in the shell",
        "the api key is ${API_KEY:-fallbackvalue123} here",
    ],
)
def test_shell_expansions_after_credential_noun_kept(text):
    # L2 decision boundary: ${...} and $(...) reference a value, they are
    # not the value — they stay exactly as written.
    assert _redact_compaction_text(text) == text


def _nested_inflight() -> dict:
    return {
        "role": "user",
        "content": f"run it, the password is {PW}",
        "display_metadata": {
            "typed_ask": f"the password is {PW}",
            "nested": {"pin": f"the password is {PW}"},
            "deep": [{"note": f"the API key is {API_KEY}"}],
            "other": 3,
        },
    }


def test_reappend_inflight_nested_display_metadata_redacted():
    # L1: nested dict/list string values must be redacted at the same
    # boundary as depth-1 values before the replay row is persisted.
    cc = _compressor()
    out = cc._reappend_inflight_user_task([_carrier(), {"role": "assistant", "content": "working"}], _nested_inflight())
    metadata = out[-1].get("display_metadata") or {}
    _assert_clean(str(metadata), PW, API_KEY)
    assert metadata["typed_ask"] == "the password is ***"
    assert metadata["nested"]["pin"] == "the password is ***"
    assert metadata["deep"][0]["note"] == "the API key is ***"
    assert metadata["other"] == 3


def test_reappend_inflight_nested_metadata_does_not_mutate_source():
    # L1 x P3: walking deeper must not regress the no-mutation contract —
    # nested containers in the replay are copies, not the caller's objects.
    cc = _compressor()
    inflight = _nested_inflight()
    before = copy.deepcopy(inflight)
    out = cc._reappend_inflight_user_task([_carrier(), {"role": "assistant", "content": "working"}], inflight)
    assert inflight == before
    replay_metadata = out[-1].get("display_metadata") or {}
    assert replay_metadata["nested"] is not inflight["display_metadata"]["nested"]
    assert replay_metadata["deep"] is not inflight["display_metadata"]["deep"]
    assert replay_metadata["deep"][0] is not inflight["display_metadata"]["deep"][0]


def test_nested_metadata_walk_is_depth_bounded():
    # L1 contract: the tree walk is bounded (a cyclic/pathological metadata
    # tree must terminate); strings past the bound pass through unscanned.
    from agent.context_compressor import (
        _COMPACTION_METADATA_MAX_DEPTH,
        _redact_metadata_tree,
    )

    def nest(depth: int):
        value = f"the password is {PW}"
        for _ in range(depth):
            value = {"pin": value}
        return value

    within = _redact_metadata_tree(nest(3))
    assert PW not in str(within)
    beyond = _redact_metadata_tree(nest(_COMPACTION_METADATA_MAX_DEPTH + 3))
    assert PW in str(beyond)
