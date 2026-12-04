"""The shape of the interface itself.

Contract §1 promises callers one handle per profile with a fixed method surface; §3 promises Hermes error types
and no ``sqlite3``; §4 promises "every method has ``method()`` and ``amethod()`` with identical semantics".

These tests are the ratchet for those promises. They fail when a method is removed or renamed, when a verb loses its
async twin, or when a signature drifts away from the Protocol — the kind of change that silently breaks callers at
import time rather than at the call site. Adding a verb is an extension and passes: the frozen set is a floor.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

import pytest

from hermes_state_store import (
    ConversationStore,
    IntegrityError,
    SqliteConversationStore,
)

#: The verbs the v1 contract freezes. Written out rather than counted, for two reasons: a removal names the verb that
#: went missing instead of reporting an off-by-one, and an *addition* is an allowed extension (the working tree already
#: carries one) while a removal is a break for every caller that spelled it. So this is a floor, not an equality —
#: `test_the_frozen_verbs_are_still_on_the_surface` is what fires on a rename.
CONTRACT_VERBS = frozenset(
    {
        "adopt_lineage_from",
        "aggregate_usage",
        "append_message",
        "append_messages",
        "archive_and_compact",
        "archive_stale_sessions",
        "clear_messages",
        "close",
        "compression_chain",
        "compression_tip",
        "conversation_revision",
        "create_session",
        "deactivate_message",
        "delete_session",
        "end_session",
        "ensure_session",
        "export_all",
        "export_session",
        "export_session_lineage",
        "find_latest_session_for_peer",
        "find_live_compression_child",
        "find_session_by_origin",
        "get_messages",
        "get_messages_as_conversation",
        "get_session",
        "get_session_usage",
        "health",
        "import_sessions",
        "latest_message_row_id",
        "list_sessions",
        "list_sessions_rich",
        "load_routing_entries",
        "logical_size_bytes",
        "message_count",
        "next_conversation_generation",
        "prune_sessions",
        "prune_stale_heartbeats",
        "publish_compression_child",
        "read_only",
        "record_model_usage",
        "register_backend_heartbeat",
        "release_compression_lock",
        "release_turn_lease",
        "replace_messages",
        "replace_routing_entries",
        "rewind_to_message",
        "runtime_store",
        "save_routing_entry",
        "schema_version",
        "search_messages",
        "search_sessions",
        "set_expiry_finalized",
        "set_title",
        "stamp_activity",
        "sweep_orphaned_sessions",
        "try_acquire_compression_lock",
        "try_acquire_turn_lease",
        "vacuum",
    }
)

#: Verbs that name something a caller could hold open, stream, or run code through. None of them may exist:
#: §1 says transactions never yield a connection and no callback runs inside a write.
FORBIDDEN_SURFACE = frozenset(
    {
        "begin",
        "commit",
        "connection",
        "cursor",
        "execute",
        "executemany",
        "executescript",
        "rollback",
        "session",
        "transaction",
        "transactional",
    }
)


def _public_names(cls: type) -> set[str]:
    return {name for name in dir(cls) if not name.startswith("_")}


def _async_names(surface: set[str]) -> set[str]:
    """Names whose ``a``-stripped form is also on the surface, e.g. ``aget_messages``."""
    return {name for name in surface if name.startswith("a") and name[1:] in surface}


def _parameters(fn: Any) -> list[tuple[str, Any, Any]]:
    """``(name, kind, default)`` per parameter, minus ``self``, defaults normalized for comparison."""
    shape = []
    for parameter in inspect.signature(fn).parameters.values():
        if parameter.name == "self":
            continue
        default = "<required>"
        if parameter.default is not inspect.Parameter.empty:
            default = parameter.default
            if hasattr(default, "value") and default.__class__.__module__.startswith(
                "persistence"
            ):
                # An enum default compares by identity across two imports; its value is the stable part.
                default = default.value
        shape.append((parameter.name, parameter.kind, default))
    return shape


@pytest.fixture(scope="module")
def surface() -> set[str]:
    return _public_names(SqliteConversationStore)


def test_the_frozen_verbs_are_still_on_the_surface(surface: set[str]) -> None:
    """Every verb the contract froze is still spelled the same way. Extensions are allowed; removals are not."""

    missing = sorted(CONTRACT_VERBS - surface)
    assert not missing, f"verbs removed or renamed on the contract surface: {missing}"


def test_the_surface_is_verbs_and_their_async_twins(surface: set[str]) -> None:
    """No loose names: the public surface is exactly ``CONTRACT_VERBS`` extensions plus one ``a`` twin each."""

    async_names = _async_names(surface)
    verbs = surface - async_names

    assert CONTRACT_VERBS <= verbs
    assert surface == verbs | {f"a{verb}" for verb in verbs}, sorted(
        surface - (verbs | {f"a{verb}" for verb in verbs})
    )


def test_every_verb_has_exactly_one_async_twin(surface: set[str]) -> None:
    async_names = _async_names(surface)
    for verb in sorted(surface - async_names):
        twin = f"a{verb}"
        assert twin in surface, f"{verb} has no async twin"
        assert inspect.iscoroutinefunction(getattr(SqliteConversationStore, twin)), (
            f"{twin} is not a coroutine function"
        )
    # ...and no async twin exists without its verb.
    for twin in sorted(async_names):
        assert twin[1:] in surface


def test_the_implementation_matches_the_protocol(surface: set[str]) -> None:
    protocol_names = _public_names(ConversationStore)

    assert surface == protocol_names, {
        "only_on_implementation": sorted(surface - protocol_names),
        "only_on_protocol": sorted(protocol_names - surface),
    }


def test_the_protocol_is_a_runtime_checkable_boundary(store: Any) -> None:
    assert isinstance(store, ConversationStore)


@pytest.mark.parametrize(
    "verb",
    ["create_session", "get_messages", "list_sessions", "delete_session", "set_title"],
)
def test_signatures_match_the_protocol(verb: str) -> None:
    """Parameter names, kinds and defaults are part of the interface: callers pass keyword arguments."""

    implementation = _parameters(getattr(SqliteConversationStore, verb))
    declared = _parameters(getattr(ConversationStore, verb))

    assert implementation == declared


def test_async_twins_declare_the_same_parameters_as_their_verb(
    surface: set[str],
) -> None:
    async_names = _async_names(surface)
    mismatched = {}
    for verb in sorted(surface - async_names):
        implementation = _parameters(getattr(SqliteConversationStore, verb))
        twin = _parameters(getattr(SqliteConversationStore, f"a{verb}"))
        if implementation != twin:
            mismatched[verb] = (implementation, twin)

    assert not mismatched


def test_no_method_offers_a_transaction_escape_hatch(surface: set[str]) -> None:
    assert surface & FORBIDDEN_SURFACE == set()


def test_no_method_takes_caller_code(surface: set[str]) -> None:
    """§1: "Transactions never run caller code." A callable parameter is how that rule gets broken."""

    offenders = {}
    for name in sorted(surface):
        parameters = inspect.signature(
            getattr(SqliteConversationStore, name)
        ).parameters
        for parameter in parameters.values():
            annotation = str(parameter.annotation)
            if (
                "Callable" in annotation
                or "sqlite3" in annotation
                or "Connection" in annotation
            ):
                offenders.setdefault(name, []).append(parameter.name)
            if parameter.default is not inspect.Parameter.empty and callable(
                parameter.default
            ):
                offenders.setdefault(name, []).append(parameter.name)

    assert not offenders


def test_read_only_and_writable_handles_are_the_same_type(open_store: Any) -> None:
    writable = open_store()
    readable = open_store(read_only=True)

    assert type(writable) is type(readable)
    assert writable.read_only() is False
    assert readable.read_only() is True


def test_async_twins_return_what_their_verbs_return(store: Any, seed: Any) -> None:
    """Semantic parity, not just a decorated name: same rows, same shapes, same order."""

    seed("parity", "one", "two")
    store.append_message("parity", {"role": "assistant", "content": "three"})

    pairs = {
        "get_session": ("parity",),
        "get_messages": ("parity",),
        "message_count": ("parity",),
        "list_sessions": (),
        "health": (),
        "schema_version": (),
        "read_only": (),
        "search_messages": ("three",),
    }
    for verb, args in pairs.items():
        sync_value = getattr(store, verb)(*args)
        async_value = asyncio.run(getattr(store, f"a{verb}")(*args))
        assert async_value == sync_value, verb


def test_async_twins_raise_the_same_error_type(store: Any) -> None:
    store.create_session("once", "cli")

    with pytest.raises(IntegrityError):
        store.create_session("once", "cli")
    with pytest.raises(IntegrityError):
        asyncio.run(store.acreate_session("once", "cli"))


def test_no_public_name_survives_from_the_legacy_session_db() -> None:
    """The compatibility shim lives in ``hermes_state``; the store itself must not grow legacy aliases."""

    surface = _public_names(SqliteConversationStore)

    assert "session_db" not in surface
    assert "SessionDB" not in surface
    assert "transcript_view" not in surface


def test_every_public_method_is_callable_on_a_live_handle(store: Any) -> None:
    """A method that exists but is not callable (a property, a stub) is still a broken contract."""

    not_callable = sorted(
        name
        for name in _public_names(type(store))
        if not callable(getattr(store, name, None))
    )

    assert not not_callable
