"""``ConversationStore`` — the frozen v1 contract surface over one profile's SQLite store.

The contract (`t_5ae018f0`, board ``hermes-stack``) fixes one interface for conversation persistence:
``ConversationStore(db_path, *, read_only=False, create=True)``, Hermes error types only, total declared ordering,
sync+async parity, and no caller code inside a transaction. This module *is* that surface. The storage engine behind
it already ships: schema, migrations, connection pooling, transaction boundaries and every repository verb live in
:mod:`persistence` and its :mod:`persistence.sqlite` backend. No table, index, file layout or write path is
redefined here — every method below is one existing repository call, which is why rows written through this store
and rows written by the rest of Hermes are the same rows.

Two things this module adds that the backend does not have:

* **The contract's vocabulary.** ``create_session(**fields)`` rather than ``create(NewSession(...))``; ``LockError``
  for contention; ``conversation_revision()`` returning ``(transcript_revision, max_message_id)``.
* **Async twins.** ``amethod`` for every ``method`` lifts the sync call onto this handle's own executor, so a gateway
  awaiter never blocks the loop and both spellings share one code path.

Decisions the contract left to this task (§15):

1. **Runtime state is a sibling, not part of ``ConversationStore``.** Admissions, worker executions and delivery
   receipts keep their own authority surface, reached with :meth:`ConversationStore.runtime_store`. A read-only
   conversation reader is therefore never handed write-authority protocols, and a transcript consumer that lists
   sessions does not inherit forty unrelated methods.
2. **No second ``SessionDB``.** §14 asked for a shim keyed on ``hermes_state.SessionDB``; the repository already
   ships one (`hermes_state.py`, removed in v0.27.0) that forwards to ``persistence_assembly.open_persistence``. New
   code imports ``ConversationStore`` from here, old code keeps importing the shim, and both land on the same file.

Deliberate non-goals: no raw SQL escape hatch (189 direct ``.execute()`` call sites are `t_5e8f574d`'s triage), no
unit-of-work handle (invariant 2), and no second profile reachable from a handle (invariant 1 — the ``db_path`` given
at construction is the only store this object can address, and a path that is not that profile's ``state.db`` is
refused rather than redirected).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import MISSING, asdict, dataclass, fields
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Optional, Protocol, Sequence, runtime_checkable

from persistence import (
    CapabilityUnsupported,
    Conflict,
    CorruptStoreError,
    MalformedSchema,
    NotFound,
    PermanentStoreError,
    PersistenceError,
    StoreContention,
    StoreUnavailable,
)
from persistence.conversation.lineage import CompressionChild
from persistence.conversation.messages import (
    ConversationRequest,
    NewMessage,
    ReplaceMode,
    TranscriptRead,
    TranscriptView,
    Watermark,
)
from persistence.conversation.sessions import (
    NewSession,
    SessionOrder,
    SessionQuery,
    SessionWindow,
    TitleSource,
)
from persistence.conversation.usage import TokenCounts, UsageDelta
from persistence.core.identity import MessageId, SessionId
from persistence.housekeeping.maintenance import PruneCriteria

__all__ = [
    "SCHEMA_VERSION",
    "ConflictError",
    "ConversationStore",
    "CorruptStoreError",
    "IntegrityError",
    "LockError",
    "NotFoundError",
    "PersistenceError",
    "RuntimeStore",
    "SchemaError",
    "SqliteConversationStore",
    "StoreHealth",
    "StoreUnavailable",
    "ValidationError",
    "conversation_store",
    "open_conversation_store",
    "open_store",
]

_log = logging.getLogger(__name__)

#: The schema this build writes; ``health().schema_version`` reports what the *file* records, which is this number
#: except during an upgrade another process has not finished (or 0 for a store nobody has initialized yet).
SCHEMA_VERSION = 34

#: ``health()`` is a whole-file ``PRAGMA integrity_check``; the contract asks for a cached answer because doctor and
#: status paths poll it. 30s measured against a 3.5 MB store: integrity ~4 ms warm, stats ~1 ms.
_HEALTH_TTL_S = 30.0

#: §10's caps. A breach raises instead of returning a partial export.
_MAX_EXPORT_SESSIONS = 500
_MAX_EXPORT_MESSAGES_PER_SESSION = 10_000
_MAX_EXPORT_MESSAGES_TOTAL = 50_000
_MAX_EXPORT_BYTES_PER_SESSION = 5 * 1024 * 1024
_MAX_EXPORT_BYTES_TOTAL = 25 * 1024 * 1024

#: Contract §3's names, mapped onto the backend's owned taxonomy by subclassing so ``except PersistenceError`` keeps
#: catching both spellings. These stay ordinary exception classes, hence picklable for executor/worker crossing.
LockError = StoreContention
NotFoundError = NotFound
ConflictError = Conflict


class SchemaError(MalformedSchema):
    """The schema is missing, older than this build, or unreadable after reconciliation."""


class IntegrityError(Conflict):
    """A uniqueness/foreign-key/check constraint refused the write (duplicate session id, unknown parent)."""


class ValidationError(PersistenceError, ValueError):
    """The caller's arguments cannot be honoured: unknown filter, negative limit, or an export over §10's caps.

    Raised only for checks made before the store is touched; a store-side refusal keeps the backend's own class.
    """


@dataclass(frozen=True)
class StoreHealth:
    """``health()``'s answer: the boolean §2 promises plus the four physical facts it names."""

    ok: bool
    schema_version: int
    journal_mode: str
    page_count: int
    freelist_count: int
    detail: Optional[str] = None


@runtime_checkable
class RuntimeStore(Protocol):
    """The sibling authority surface §15 defers here: worker executions, never transcript data.

    Reached with :meth:`ConversationStore.runtime_store`. Same file, same writer, different authority: every verb is
    fenced by an epoch + generation, which is exactly why a transcript reader must not be handed one by default.
    """

    def adopt(self, *, epoch: Any, execution_id: Any, session_id: Any, generation: Any,
              adoption_secret: str) -> Any:
        """Take over an execution whose owner vanished, given the secret it was registered with."""
        ...

    def has_live_worker(self) -> bool:
        """Whether any worker execution is currently live on this store."""
        ...


def _store_path_conflict(given: Path, resolved: Path) -> str:
    return (f"db_path {str(given)!r} is not this profile's store ({resolved.name!r}); a ConversationStore may only "
            f"address the store its own profile owns")


@runtime_checkable
class ConversationStore(Protocol):
    """The frozen v1 interface. ``read_only=True`` handles serve every read and refuse every write.

    Every method has an awaitable twin ``a<method>`` with the same signature and semantics.
    """

    # ── §2 lifecycle ─────────────────────────────────────────────────────────────────────────────────────────
    def close(self) -> None:
        """Release this handle; idempotent. The writer claim is returned through the store registry, never from a
        caller, and the handle stops serving reads."""
        ...

    def __enter__(self) -> ConversationStore:
        """Return this handle for ``with``; the block's exit releases it through :meth:`close`.

        Declared on the protocol because the implementation already supports it and every read-only caller wants
        ``with conversation_store(read_only=True) as store:``. A protocol that omits the dunders does not just lack
        documentation — it makes a type checker reject the only correct way to spell a scoped read.
        """
        ...

    def __exit__(self, *exc: object) -> None:
        """Release the handle even when the block raised; exceptions propagate."""
        ...

    def health(self) -> StoreHealth:
        """Cached ``PRAGMA integrity_check`` plus schema version, journal mode and page counts. Never creates,
        migrates or repairs, so a read-only open can call it."""
        ...

    def schema_version(self) -> int:
        """The version the file records; 0 when the file, its table or its row is absent."""
        ...

    def read_only(self) -> bool:
        """True for a reader's handle."""
        ...

    # ── §4 sessions ──────────────────────────────────────────────────────────────────────────────────────────
    def create_session(self, session_id: str, source: str, **fields: Any) -> str:
        """Insert a session; a duplicate id raises :class:`IntegrityError`. Returns the id."""
        ...

    def ensure_session(self, session_id: str, source: str = "unknown", **fields: Any) -> str:
        """Return the existing session or create it; concurrent callers converge on one row. Returns the id."""
        ...

    def get_session(self, session_id: str) -> Optional[dict[str, Any]]:
        """The session row, or ``None`` when this profile has never stored that id."""
        ...

    def list_sessions(self, *, source: Optional[str] = None, include_archived: bool = False,
                      older_than: Optional[float] = None, limit: Optional[int] = None, offset: int = 0,
                      order: str = "started_desc", **filters: Any) -> list[dict[str, Any]]:
        """Rows in the declared order (ties by row id). ``older_than`` is exclusive on ``started_at``; ``limit`` and
        ``offset`` apply after ordering. An unknown filter key raises :class:`ValidationError`."""
        ...

    def list_sessions_rich(self, **kwargs: Any) -> list[dict[str, Any]]:
        """``list_sessions`` including the counters, cost and preview columns."""
        ...

    def list_gateway_sessions(self, *, platform: Optional[str] = None,
                              active_only: bool = True) -> list[dict[str, Any]]:
        """The newest row per gateway routing key (rows carrying a ``session_key``), newest activity first.

        Each dict is the session row exactly as :meth:`get_session` returns it (``id``, ``session_key``, ``origin_json``
        and the rest) plus ``origin`` (the decoded ``origin_json``, or ``None``) and ``last_active`` (epoch seconds of
        the newest trusted activity, else ``None``). ``platform`` matches ``source`` without case; ``active_only``
        drops rows that have ended. Three declared readers — ``hermes status``, the gateway channel directory and
        plugin code — dedupe by routing key, so the order is total: ``last_active`` descending, then ``started_at``
        descending, then the id.
        """
        ...

    def end_session(self, session_id: str, reason: str = "ended") -> None:
        """Set ``ended_at``/``end_reason``; ending an ended session is a no-op."""
        ...

    def delete_session(self, session_id: str, *, cascade_delegates: bool = True) -> list[str]:
        """Delete the session and, by default, its delegate/compression descendants in one transaction; returns the
        ids removed. An unknown id raises :class:`NotFoundError`."""
        ...

    def set_title(self, session_id: str, title: Optional[str], source: Optional[str] = None) -> bool:
        """Write (or clear) a title; True when the row changed."""
        ...

    def set_expiry_finalized(self, session_id: str, finalized: bool = True) -> bool:
        """Latch the expiry-finalized flag; no sweep reads it, so clearing it is always safe."""
        ...

    def stamp_activity(self, session_id: str, description: Optional[str] = None,
                       provenance: Optional[str] = None, *, at: Optional[float] = None) -> None:
        """Record activity. Best-effort by §4: a locked store is skipped, never raised."""
        ...

    def find_session_by_origin(self, platform: str, chat_id: str, thread_id: Optional[str] = None,
                               user_id: Optional[str] = None) -> Optional[str]:
        """The session id the routing table points at for this chat/thread, or ``None``."""
        ...

    # ── §5 messages ──────────────────────────────────────────────────────────────────────────────────────────
    def append_message(self, session_id: str, message: Mapping[str, Any]) -> int:
        """Append one row and return its id, in one transaction with no caller code inside it."""
        ...

    def append_messages(self, session_id: str, messages: Sequence[Mapping[str, Any]]) -> list[int]:
        """Append a batch atomically; returns the new row ids in order."""
        ...

    def get_messages(self, session_id: str, *, include_inactive: bool = False,
                     include_compacted: bool = False, around: Optional[int] = None,
                     window: Optional[int] = None, limit: Optional[int] = None,
                     offset: int = 0) -> list[dict[str, Any]]:
        """Rows ordered by ``(timestamp, id)``. ``around`` anchors on one row id with ``window`` rows each side."""
        ...

    def get_messages_as_conversation(self, session_id: str, *, include_ancestors: bool = False
                                     ) -> list[dict[str, Any]]:
        """The active-only replay projection a model sees, not the stored rows."""
        ...

    def replace_messages(self, session_id: str, messages: Sequence[Mapping[str, Any]], *,
                         active_only: bool = False) -> int:
        """Full rewrite in one transaction; with ``active_only`` prior rows are archived rather than destroyed."""
        ...

    def clear_messages(self, session_id: str) -> None:
        """Remove every row of the session's transcript."""
        ...

    def deactivate_message(self, session_id: str, row_id: int) -> int:
        """Hide one row from the active view; returns the number of rows affected (0 or 1)."""
        ...

    def rewind_to_message(self, session_id: str, target_message_id: int) -> int:
        """Drop the user turn starting at ``target_message_id`` and everything after it; returns rows rewound."""
        ...

    def archive_and_compact(self, session_id: str, compacted_messages: Sequence[Mapping[str, Any]], *,
                            watermark_row_id: Optional[int] = None, carried_tail_count: int = 0) -> int:
        """Replace the active transcript with a compaction summary, archiving the rows it covers."""
        ...

    def latest_message_row_id(self, session_id: str, role: str = "user", offset: int = 0) -> Optional[int]:
        """Newest (or ``offset``-th newest) row id for a role, or ``None``."""
        ...

    def message_count(self, session_id: Optional[str] = None) -> int:
        """Rows in the session's display view; with no session, every row in the store."""
        ...

    def conversation_revision(self, session_id: str, *, include_ancestors: bool = False
                              ) -> tuple[int, Optional[int]]:
        """``(transcript_revision, max_active_message_id)`` — the fingerprint every write changes."""
        ...

    # ── §6 search ────────────────────────────────────────────────────────────────────────────────────────────
    def search_messages(self, query: str, *, session_ids: Optional[Sequence[str]] = None, limit: int = 50,
                        offset: int = 0, source: Optional[str] = None) -> list[dict[str, Any]]:
        """FTS5 hits (``>>>term<<<`` snippet markers) ordered by rank then id."""
        ...

    def search_sessions(self, query: str, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        """Sessions whose text matches, newest activity first."""
        ...

    # ── §7 usage ─────────────────────────────────────────────────────────────────────────────────────────────
    def record_model_usage(self, session_id: str, usage: Mapping[str, Any]) -> None:
        """Add one API call's tokens/cost to the session's counters."""
        ...

    def get_session_usage(self, session_id: str) -> Optional[dict[str, Any]]:
        """The session's token/cost counters, or ``None`` for an unknown id."""
        ...

    def aggregate_usage(self, *, source: Optional[str] = None, since: Optional[float] = None,
                        until: Optional[float] = None,
                        group_by: Sequence[str] = ("model", "provider")) -> dict[str, Any]:
        """Usage rolled up by any of ``model``, ``provider``, ``route``, ``day``, ``session``.

        ``source`` is part of the frozen signature but refused with ``CapabilityUnsupported``: the rollups
        carry no source dimension, and a silently unfiltered answer is worse than a refusal.
        """
        ...

    # ── §8 compression and lineage ───────────────────────────────────────────────────────────────────────────
    def try_acquire_compression_lock(self, session_id: str, holder: str,
                                     ttl_seconds: float = 300.0) -> bool:
        """Take the per-session compression lock; False when another holder holds an unexpired one."""
        ...

    def release_compression_lock(self, session_id: str, holder: str) -> None:
        """Release the lock if ``holder`` owns it; a mismatched holder is a no-op, not an error."""
        ...

    def try_acquire_turn_lease(self, session_id: str, holder: str, ttl_seconds: float = 300.0) -> bool:
        """Take the session's turn lease so two workers cannot write the same turn."""
        ...

    def release_turn_lease(self, session_id: str, holder: str) -> None:
        """Release the turn lease if ``holder`` owns it."""
        ...

    def publish_compression_child(self, parent_session_id: str, child_session_id: str, *,
                                  handoff: Sequence[Mapping[str, Any]] = (), source: str = "compression",
                                  model: Optional[str] = None, watermark_row_id: Optional[int] = None,
                                  lock_holder: Optional[str] = None) -> int:
        """Record a compression continuation child (plus the handoff rows) so the lineage stays walkable."""
        ...

    def find_live_compression_child(self, parent_session_id: str) -> Optional[dict[str, Any]]:
        """The still-open continuation at the tip of the parent's compression chain, or ``None``."""
        ...

    def compression_chain(self, session_id: str) -> list[str]:
        """The compression chain ending at this session, oldest first."""
        ...

    def compression_tip(self, session_id: str) -> Optional[str]:
        """The newest session of the chain ending at ``session_id``. A session that nothing continues is its own
        tip — an unknown id included, since the chain is then that id alone. Only a backend with no lineage row at
        all answers ``None``."""
        ...

    # ── §9 routing, identity, heartbeats ─────────────────────────────────────────────────────────────────────
    def save_routing_entry(self, scope: str, session_key: str, entry: Mapping[str, Any]) -> None:
        """Point a chat/thread key at a session."""
        ...

    def replace_routing_entries(self, scope: str, entries: Mapping[str, Mapping[str, Any]]) -> set[str]:
        """Rewrite a routing scope in one transaction; returns the keys it refused to save because their route is
        retired (their session is gone/fenced), which therefore leave the index instead of pointing at a corpse."""
        ...

    def load_routing_entries(self, scope: str = "") -> dict[str, dict[str, Any]]:
        """Every entry of a routing scope, decoded; a corrupt row is skipped, never fatal."""
        ...

    def find_latest_session_for_peer(self, source: str, session_key: str) -> Optional[dict[str, Any]]:
        """The most recent session for a reused peer key, whether or not routing still points at it."""
        ...

    def next_conversation_generation(self, source: str, session_key: str) -> int:
        """Advance and return the monotonic generation for a reused peer key; never collected."""
        ...

    def register_backend_heartbeat(self, backend_id: str, pid: int, profile: str = "", host: str = "",
                                   *, started_at: Optional[float] = None) -> None:
        """Publish this backend's liveness row (upsert by ``backend_id``)."""
        ...

    def prune_stale_heartbeats(self, max_age_seconds: float) -> list[str]:
        """Delete heartbeat rows with no beat inside ``max_age_seconds``; returns their ids."""
        ...

    # ── §10 portability ──────────────────────────────────────────────────────────────────────────────────────
    def export_session(self, session_id: str, *, include_compacted: bool = False) -> Optional[dict[str, Any]]:
        """One session as a JSON-ready payload :meth:`import_sessions` accepts back."""
        ...

    def export_session_lineage(self, session_id: str, *, include_compacted: bool = False
                               ) -> Optional[dict[str, Any]]:
        """Every segment of a session's compression lineage as one payload."""
        ...

    def export_all(self, *, source: Optional[str] = None, include_compacted: bool = False
                   ) -> list[dict[str, Any]]:
        """Every session, bounded by §10's caps; a breach raises :class:`ValidationError`."""
        ...

    def import_sessions(self, sessions: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """Import payloads in one transaction: existing ids are skipped. Returns ``{imported, skipped, errors}``."""
        ...

    def adopt_lineage_from(self, donor_store: ConversationStore, session_id: str, *,
                           retire_donor: bool = True) -> dict[str, Any]:
        """Copy one session's lineage from ``donor_store`` into this store in one import transaction."""
        ...

    # ── §11 maintenance (scheduled, never on a request path) ─────────────────────────────────────────────────
    def prune_sessions(self, *, older_than_days: Optional[float] = None, source: Optional[str] = None,
                       criteria: PruneCriteria | Mapping[str, Any] | None = None) -> int:
        """Delete the sessions matching the criteria; returns how many were removed."""
        ...

    def archive_stale_sessions(self, idle_days: float, *, exclude_pinned: bool = True) -> int:
        """Archive sessions idle longer than ``idle_days``; returns how many changed."""
        ...

    def vacuum(self) -> int:
        """Rebuild the file and return the bytes reclaimed."""
        ...

    def logical_size_bytes(self) -> Optional[int]:
        """Bytes the store's pages occupy, excluding the WAL; ``None`` when it cannot be measured."""
        ...

    def sweep_orphaned_sessions(self, **bounds: Any) -> int:
        """Delete ghost rows left by a crashed process; returns how many were removed."""
        ...

    # ── the sibling authority surface (§15 decision 1) ───────────────────────────────────────────────────────
    def runtime_store(self) -> RuntimeStore:
        """The worker-execution authority for this same store; never transcript data."""
        ...


    # async parity: generated from the implementation below, one stub per twin
    async def aclose(self) -> None: ...
    async def ahealth(self) -> StoreHealth: ...
    async def aschema_version(self) -> int: ...
    async def aread_only(self) -> bool: ...
    async def acreate_session(self, session_id: str, source: str, **fields: Any) -> str: ...
    async def aensure_session(self, session_id: str, source: str='unknown', **fields: Any) -> str: ...
    async def aget_session(self, session_id: str) -> Optional[dict[str, Any]]: ...
    async def alist_sessions(self, *, source: Optional[str]=None, include_archived: bool=False, older_than: Optional[float]=None, limit: Optional[int]=None, offset: int=0, order: str='started_desc', **filters: Any) -> list[dict[str, Any]]: ...
    async def alist_sessions_rich(self, **kwargs: Any) -> list[dict[str, Any]]: ...
    async def alist_gateway_sessions(self, *, platform: Optional[str]=None, active_only: bool=True) -> list[dict[str, Any]]: ...
    async def aend_session(self, session_id: str, reason: str='ended') -> None: ...
    async def adelete_session(self, session_id: str, *, cascade_delegates: bool=True) -> list[str]: ...
    async def aset_title(self, session_id: str, title: Optional[str], source: Optional[str]=None) -> bool: ...
    async def aset_expiry_finalized(self, session_id: str, finalized: bool=True) -> bool: ...
    async def astamp_activity(self, session_id: str, description: Optional[str]=None, provenance: Optional[str]=None, *, at: Optional[float]=None) -> None: ...
    async def afind_session_by_origin(self, platform: str, chat_id: str, thread_id: Optional[str]=None, user_id: Optional[str]=None) -> Optional[str]: ...
    async def aappend_message(self, session_id: str, message: Mapping[str, Any]) -> int: ...
    async def aappend_messages(self, session_id: str, messages: Sequence[Mapping[str, Any]]) -> list[int]: ...
    async def aget_messages(self, session_id: str, *, include_inactive: bool=False, include_compacted: bool=False, around: Optional[int]=None, window: Optional[int]=None, limit: Optional[int]=None, offset: int=0) -> list[dict[str, Any]]: ...
    async def aget_messages_as_conversation(self, session_id: str, *, include_ancestors: bool=False) -> list[dict[str, Any]]: ...
    async def areplace_messages(self, session_id: str, messages: Sequence[Mapping[str, Any]], *, active_only: bool=False) -> int: ...
    async def aclear_messages(self, session_id: str) -> None: ...
    async def adeactivate_message(self, session_id: str, row_id: int) -> int: ...
    async def arewind_to_message(self, session_id: str, target_message_id: int) -> int: ...
    async def aarchive_and_compact(self, session_id: str, compacted_messages: Sequence[Mapping[str, Any]], *, watermark_row_id: Optional[int]=None, carried_tail_count: int=0) -> int: ...
    async def alatest_message_row_id(self, session_id: str, role: str='user', offset: int=0) -> Optional[int]: ...
    async def amessage_count(self, session_id: Optional[str]=None) -> int: ...
    async def aconversation_revision(self, session_id: str, *, include_ancestors: bool=False) -> tuple[int, Optional[int]]: ...
    async def asearch_messages(self, query: str, *, session_ids: Optional[Sequence[str]]=None, limit: int=50, offset: int=0, source: Optional[str]=None) -> list[dict[str, Any]]: ...
    async def asearch_sessions(self, query: str, *, limit: int=50, offset: int=0) -> list[dict[str, Any]]: ...
    async def arecord_model_usage(self, session_id: str, usage: Mapping[str, Any]) -> None: ...
    async def aget_session_usage(self, session_id: str) -> Optional[dict[str, Any]]: ...
    async def aaggregate_usage(self, *, source: Optional[str]=None, since: Optional[float]=None, until: Optional[float]=None, group_by: Sequence[str]=('model', 'provider')) -> dict[str, Any]: ...
    async def atry_acquire_compression_lock(self, session_id: str, holder: str, ttl_seconds: float=300.0) -> bool: ...
    async def arelease_compression_lock(self, session_id: str, holder: str) -> None: ...
    async def atry_acquire_turn_lease(self, session_id: str, holder: str, ttl_seconds: float=300.0) -> bool: ...
    async def arelease_turn_lease(self, session_id: str, holder: str) -> None: ...
    async def apublish_compression_child(self, parent_session_id: str, child_session_id: str, *, handoff: Sequence[Mapping[str, Any]]=(), source: str='compression', model: Optional[str]=None, watermark_row_id: Optional[int]=None, lock_holder: Optional[str]=None) -> int: ...
    async def afind_live_compression_child(self, parent_session_id: str) -> Optional[dict[str, Any]]: ...
    async def acompression_chain(self, session_id: str) -> list[str]: ...
    async def acompression_tip(self, session_id: str) -> Optional[str]: ...
    async def asave_routing_entry(self, scope: str, session_key: str, entry: Mapping[str, Any]) -> None: ...
    async def areplace_routing_entries(self, scope: str, entries: Mapping[str, Mapping[str, Any]]) -> set[str]: ...
    async def aload_routing_entries(self, scope: str='') -> dict[str, dict[str, Any]]: ...
    async def afind_latest_session_for_peer(self, source: str, session_key: str) -> Optional[dict[str, Any]]: ...
    async def anext_conversation_generation(self, source: str, session_key: str) -> int: ...
    async def aregister_backend_heartbeat(self, backend_id: str, pid: int, profile: str='', host: str='', *, started_at: Optional[float]=None) -> None: ...
    async def aprune_stale_heartbeats(self, max_age_seconds: float) -> list[str]: ...
    async def aexport_session(self, session_id: str, *, include_compacted: bool=False) -> Optional[dict[str, Any]]: ...
    async def aexport_session_lineage(self, session_id: str, *, include_compacted: bool=False) -> Optional[dict[str, Any]]: ...
    async def aexport_all(self, *, source: Optional[str]=None, include_compacted: bool=False) -> list[dict[str, Any]]: ...
    async def aimport_sessions(self, sessions: Sequence[Mapping[str, Any]]) -> dict[str, Any]: ...
    async def aadopt_lineage_from(self, donor_store: ConversationStore, session_id: str, *, retire_donor: bool=True) -> dict[str, Any]: ...
    async def aprune_sessions(self, *, older_than_days: Optional[float]=None, source: Optional[str]=None, criteria: PruneCriteria | Mapping[str, Any] | None=None) -> int: ...
    async def aarchive_stale_sessions(self, idle_days: float, *, exclude_pinned: bool=True) -> int: ...
    async def avacuum(self) -> int: ...
    async def alogical_size_bytes(self) -> Optional[int]: ...
    async def asweep_orphaned_sessions(self, **bounds: Any) -> int: ...
    async def aruntime_store(self) -> RuntimeStore: ...

#: The fields only ``SessionRepository.create_exclusive`` accepts — its route is the atomic insert (one
#: ``BEGIN IMMEDIATE`` with the existence check inside), so any field it alone understands must route there.
#: ``title`` is the one such field: ``NewSession`` carries no title (the backend writes it through the title
#: policy), which is why this set, not ``NewSession``'s field list, is the valid-field allowlist's second half.
_EXCLUSIVE_ONLY_FIELDS = frozenset({"model", "model_config", "system_prompt", "title"})


class SqliteConversationStore:
    """``ConversationStore`` over one profile's ``state.db``. One repository call per method."""

    def __init__(self, db_path: str | Path, *, read_only: bool = False, create: bool = True) -> None:
        from persistence_assembly import profile_scope, store_location

        self._db_path = Path(db_path).expanduser()
        self._read_only = bool(read_only)
        self._closed = False
        self._health: Optional[StoreHealth] = None
        self._health_at = 0.0
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="conversation-store")
        self._stack = ExitStack()
        self._admin: Any = None

        # Invariant 1: the path given is the whole reach of this handle. The scope is derived from its directory, and
        # a path that is not that scope's own state.db is refused instead of silently redirected to one.
        self._scope = profile_scope(home=self._db_path.parent)
        resolved = store_location(self._scope)
        if resolved is None:  # pragma: no cover -- a scope always resolves a location
            raise StoreUnavailable(f"cannot resolve a store location for {self._db_path.parent}")
        if Path(resolved) != self._db_path.resolve():
            raise ValidationError(_store_path_conflict(self._db_path, Path(resolved)))

        # A read-only handle can never create the file, so "missing" is an error for it even when ``create=True``:
        # §2 promises ``NotFoundError`` for a file this handle cannot open, and a reader on nothing is that case.
        if create and not self._read_only:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        elif not self._db_path.exists():
            raise NotFoundError("store", str(self._db_path))

        from persistence_assembly import open_persistence, open_persistence_reader

        if self._read_only:
            # Invariant 5: a reader never migrates or heals the file it opens.
            self._backend = self._stack.enter_context(open_persistence_reader(self._db_path))
        else:
            # ``eager`` runs schema create/migrations at open, so ``create=True`` means the database is current
            # before the first call instead of "after the first write", and an older file migrates on open. A
            # ``create=False`` handle for a missing file already raised above, so eager can never create one.
            self._backend = open_persistence(self._scope, eager=True)
            self._stack.callback(self._backend.close)

    # ── plumbing ─────────────────────────────────────────────────────────────────────────────────────────────

    @property
    def _store(self) -> Any:
        """This handle's persistence backend.

        Every method reaches the backend through here, so this one guard is what keeps a closed handle a contract
        error (``StoreUnavailable``) instead of a backend ``RuntimeError`` leaking out of read paths that never
        call ``_guard_write``. ``close()`` does not read this property, so it stays idempotent.
        """
        if self._closed:
            raise StoreUnavailable("conversation store handle is closed")
        return self._backend

    def _guard_open(self) -> None:
        if self._closed:
            raise StoreUnavailable("conversation store handle is closed")

    def _guard_write(self) -> None:
        self._guard_open()
        if self._read_only:
            raise CapabilityUnsupported("conversation store handle is read-only")

    def _sessions(self) -> Any:
        self._guard_open()
        return self._store.sessions

    def _messages(self) -> Any:
        self._guard_open()
        return self._store.messages

    def _media_root(self) -> str:
        """Where session media lives for this store: the profile's native-inputs root, else a sibling ``media``."""
        try:
            from gateway.session_ingress_media import native_inputs_root

            return str(native_inputs_root())
        except Exception:  # health: allow BLE001 -- a delete must not be blocked by a missing gateway module
            return str(self._db_path.parent / "media")

    def _admin_door(self) -> Any:
        if self._admin is None:
            from persistence_assembly import open_store_admin

            self._admin = open_store_admin(self._db_path, read_only=True)
        return self._admin

    async def _run(self, verb: str, *args: Any, **kwargs: Any) -> Any:
        # One thread hop per call, on this handle's own executor: the store's writes are synchronous by design
        # (invariant 2 — no caller code inside a transaction), so the await is where the loop regains control.
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, lambda: getattr(self, verb)(*args, **kwargs))

    # ── §2 lifecycle ─────────────────────────────────────────────────────────────────────────────────────────

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._stack.close()
        finally:
            self._executor.shutdown(wait=False)

    def health(self) -> StoreHealth:
        self._guard_open()
        now = time.monotonic()
        if self._health is not None and now - self._health_at < _HEALTH_TTL_S:
            return self._health

        probe = self._store.health.probe()
        version = int(self._store.health.schema_version())
        stats: Mapping[str, Any] = {}
        integrity = "unreadable"
        admin = self._admin_door()
        try:
            stats = admin.stats()
            integrity = admin.integrity_check()
        except Exception as exc:  # health: allow BLE001 -- a store mid-upgrade still answers, with a detail
            integrity = f"{type(exc).__name__}: {exc}"
        ok = probe.status == "ok" and probe.detail is None and integrity == "ok"
        detail = None if ok else (probe.detail or integrity)
        self._health = StoreHealth(
            ok=ok,
            schema_version=version,
            journal_mode=str(stats.get("journal_mode") or ""),
            page_count=int(stats.get("page_count") or 0),
            freelist_count=int(stats.get("freelist_count") or 0),
            detail=detail,
        )
        self._health_at = now
        return self._health

    def schema_version(self) -> int:
        self._guard_open()
        return int(self._store.health.schema_version())

    def read_only(self) -> bool:
        return self._read_only

    # ── §4 sessions ─────────────────────────────────────────────────────────────────────────────────────────

    def create_session(self, session_id: str, source: str, **fields: Any) -> str:
        self._guard_write()
        if not session_id:
            raise ValidationError("session_id must not be empty")
        if not isinstance(source, str):
            raise ValidationError(f"source must be a string, not {type(source).__name__}")
        if not source:
            raise ValidationError("source must not be empty")
        unknown = set(fields) - set(NewSession.__dataclass_fields__) - _EXCLUSIVE_ONLY_FIELDS
        if unknown:
            raise ValidationError(f"unknown session fields: {', '.join(sorted(unknown))}")

        # ``create_exclusive`` is the only atomic insert; it takes a narrower field set than ``NewSession``, so a
        # caller asking for the wider one gets the plain insert behind an existence check (and told so here).
        # ``title`` is exclusive-only: ``NewSession`` has no such field (the backend writes it through the title
        # policy), so it can never be passed to ``create`` and belongs in the narrow route by construction.
        if set(fields) <= _EXCLUSIVE_ONLY_FIELDS:
            try:
                self._store.sessions.create_exclusive(session_id, source=source, **fields)
            except Conflict as exc:
                raise IntegrityError("session", session_id) from exc
            return session_id
        if self._store.sessions.get(session_id) is not None:
            raise IntegrityError("session", session_id)
        self._store.sessions.create(NewSession(session_id=SessionId(session_id), source=source, **fields))
        return session_id

    def ensure_session(self, session_id: str, source: str = "unknown", **fields: Any) -> str:
        self._guard_write()
        if self._store.sessions.get(session_id) is not None:
            return session_id
        try:
            return self.create_session(session_id, source, **fields)
        except IntegrityError:
            return session_id  # lost the race; the winner's row is the answer §4 asks for

    def get_session(self, session_id: str) -> Optional[dict[str, Any]]:
        record = self._sessions().get(session_id)
        return None if record is None else record.as_session_row()

    def list_sessions(self, *, source: Optional[str] = None, include_archived: bool = False,
                      older_than: Optional[float] = None, limit: Optional[int] = None, offset: int = 0,
                      order: str = "started_desc", **filters: Any) -> list[dict[str, Any]]:
        if limit is not None and limit < 0:
            raise ValidationError("limit must not be negative")
        if offset < 0:
            raise ValidationError("offset must not be negative")
        query_kwargs = self._session_query(filters, source=source, include_archived=include_archived)
        ascending = order.endswith("_asc")
        if order not in {"started_desc", "started_asc", "updated_desc", "updated_asc"}:
            raise ValidationError(
                f"unknown order {order!r}; expected started_desc, started_asc, updated_desc or updated_asc")
        query_kwargs["order"] = (SessionOrder.LAST_ACTIVE if order.startswith("updated")
                                 else SessionOrder.STARTED_AT)
        query = SessionQuery(**query_kwargs)

        # The backend pages in its own order only — newest first, by ``STARTED_AT`` or ``LAST_ACTIVE`` — and it
        # applies ``SessionWindow`` to *that* sequence. So a descending request is one backend call, while two
        # shapes cannot be: they need the whole matching set before the window means what §4 says it means.
        #
        #  * ``*_asc`` — the backend has no ascending cursor. A window taken there pages from the wrong end:
        #    ``limit=2, order="started_asc"`` used to return the two *newest* rows, reversed, and drop the rest.
        #  * ``older_than`` — an exclusive post-filter would trim a page the backend had already cut, so a
        #    bounded request could come back empty while matching rows existed further back.
        #
        # Both are served by one unpaged read, then reversed/trimmed here. Exact for every filter, including the
        # ones ``SessionCountQuery`` cannot express (``id_query``, ``search_text``, ``session_key``,
        # ``workspace_key``, ...), which is why an offset-from-the-end count is not an option. The cost is one
        # full read of the *matching* sessions per ascending or age-filtered page; the naive alternative is
        # silently wrong, which is worse than slow.
        if ascending or older_than is not None:
            rows = [entry.as_list_row()
                    for entry in self._store.sessions.list_sessions(query, SessionWindow(limit=None))]
            if older_than is not None:
                rows = [row for row in rows
                        if row.get("started_at") is not None and row["started_at"] < older_than]
            if ascending:
                rows.reverse()
            return rows[offset:] if limit is None else rows[offset:offset + limit]

        page_limit = limit if limit is not None else _SCAN_LIMIT
        window = SessionWindow(limit=page_limit, offset=offset)
        return [entry.as_list_row()
                for entry in self._store.sessions.list_sessions(query, window)]

    def list_sessions_rich(self, **kwargs: Any) -> list[dict[str, Any]]:
        # The backend's list row already carries counters, cost and preview, so "rich" is the same read. The method
        # stays because §4 freezes the name: a caller must never have to guess which spelling is the cheap one.
        return self.list_sessions(**kwargs)

    def list_gateway_sessions(self, *, platform: Optional[str] = None,
                              active_only: bool = True) -> list[dict[str, Any]]:
        # One repository call, like every verb here: the routing-key dedupe (newest row per ``session_key``) is the
        # backend's SQL, and ``origin``/``last_active`` are the domain fields the three readers were reaching for
        # through ``open_persistence`` directly. Sorting again here is not redundant: the SQL orders by
        # ``last_active`` alone, so two rows with the same stamp (or two NULLs) came back in whatever order SQLite
        # produced, and the declared order must be total for a reader that shows one row per routing key.
        rows = [
            {**entry.session.as_session_row(), "origin": entry.session.origin,
             "last_active": entry.last_active}
            for entry in self._sessions().list_gateway_sessions(platform=platform, active_only=active_only)
        ]
        rows.sort(key=lambda row: (-(row["last_active"] or 0.0), -(row["started_at"] or 0.0),
                                   str(row["id"])))
        return rows

    @staticmethod
    def _session_query(filters: Mapping[str, Any], *, source: Optional[str],
                       include_archived: bool) -> dict[str, Any]:
        unknown = set(filters) - set(SessionQuery.__dataclass_fields__)
        if unknown:
            raise ValidationError(f"unknown session filters: {', '.join(sorted(unknown))}")
        query_kwargs = dict(filters)
        if source is not None:
            query_kwargs.setdefault("sources", (source,))
        if include_archived:
            query_kwargs["include_archived"] = True
        return query_kwargs

    def end_session(self, session_id: str, reason: str = "ended") -> None:
        self._guard_write()
        if self._store.sessions.get(session_id) is None:
            raise NotFoundError("session", session_id)
        if self._store.sessions.get(session_id).ended_at is not None:  # type: ignore[union-attr]
            return  # §4: idempotent
        try:
            self._store.sessions.end(session_id, reason)
        except NotFoundError:
            return  # deleted between the check and the write; the outcome §4 wants is the same

    def delete_session(self, session_id: str, *, cascade_delegates: bool = True) -> list[str]:
        self._guard_write()
        if self._store.sessions.get(session_id) is None:
            raise NotFoundError("session", session_id)
        # ``descendants`` is the cascade set *downward* -- the session plus every session whose parent chain reaches
        # it, compression children included. ``delete(include_compression_chain=True)`` is the opposite direction
        # (it removes the ancestors too), so a caller deleting a compression child would lose its parent's history.
        targets = [session_id]
        if cascade_delegates:
            targets = [str(edge.session_id) for edge in self._store.sessions.descendants(session_id)]
        outcome = self._store.sessions.delete_many(
            targets, include_compression_chain=False, media_root=self._media_root())
        return [str(sid) for sid in outcome.removed_ids]

    def set_title(self, session_id: str, title: Optional[str], source: Optional[str] = None) -> bool:
        self._guard_write()
        if source is None:
            return bool(self._store.sessions.set_title(session_id, title or None))
        title_source = _enum(TitleSource, source, "title source")
        if title_source is TitleSource.USER:
            # "user" describes *who* wrote the title, not which automatic titler did — so it takes the manual
            # path. ``set_auto_title`` only ranks derived/llm against the row and raises ``ValueError`` for
            # "user", which is how a documented source value ended up unusable.
            return bool(self._store.sessions.set_title(session_id, title or None))
        if not title:
            raise ValidationError("an auto title needs a non-empty title")
        return bool(self._store.sessions.set_auto_title(session_id, title, source=title_source))

    def set_expiry_finalized(self, session_id: str, finalized: bool = True) -> bool:
        self._guard_write()
        return bool(self._store.sessions.set_expiry_finalized(session_id, finalized))

    def stamp_activity(self, session_id: str, description: Optional[str] = None,
                       provenance: Optional[str] = None, *, at: Optional[float] = None) -> None:
        self._guard_write()
        try:
            self._store.sessions.touch_activity(
                session_id, at, description=description, provenance=provenance)
        except (StoreContention, StoreUnavailable, NotFoundError):
            # §4: activity stamps are best-effort -- a busy store or a just-deleted session is skipped, not raised.
            return

    def find_session_by_origin(self, platform: str, chat_id: str, thread_id: Optional[str] = None,
                               user_id: Optional[str] = None) -> Optional[str]:
        found = self._store.routing.session_for_origin(
            platform=platform, chat_id=chat_id, thread_id=thread_id, user_id=user_id)
        return None if found is None else str(found)

    # ── §5 messages ─────────────────────────────────────────────────────────────────────────────────────────

    def append_message(self, session_id: str, message: Mapping[str, Any]) -> int:
        self._guard_write()
        return int(self._messages().append(session_id, _new_message(message)))

    def append_messages(self, session_id: str, messages: Sequence[Mapping[str, Any]]) -> list[int]:
        self._guard_write()
        if not messages:
            return []
        result = self._messages().append_batch(session_id, _message_batch(messages))
        return [int(outcome.id) for outcome in result.outcomes]

    def get_messages(self, session_id: str, *, include_inactive: bool = False,
                     include_compacted: bool = False, around: Optional[int] = None,
                     window: Optional[int] = None, limit: Optional[int] = None,
                     offset: int = 0) -> list[dict[str, Any]]:
        repository = self._messages()
        if around is not None:
            anchored = repository.read_around(session_id, MessageId(around),
                                              window=window if window is not None else 5)
            return [_transcript_row(row) for row in anchored.window]
        # View choice mirrors the legacy ``SessionDB`` mapping exactly (``_transcript_view`` in hermes_state.py):
        # ``include_inactive`` is the widest request — every row, rewound ones included — while
        # ``include_compacted`` adds the compaction-archived rows back to the live view. Swapping the two looks
        # harmless and silently hides rewound turns from callers that asked for them.
        if include_inactive:
            view = TranscriptView.ALL
        elif include_compacted:
            view = TranscriptView.DISPLAY
        else:
            view = TranscriptView.ACTIVE
        rows = repository.read_transcript(
            session_id, TranscriptRead(view=view, limit=limit, offset=offset))
        return [_transcript_row(row) for row in rows]

    def get_messages_as_conversation(self, session_id: str, *, include_ancestors: bool = False
                                     ) -> list[dict[str, Any]]:
        rows = self._messages().read_conversation(
            session_id, ConversationRequest(include_lineage=include_ancestors))
        return [dict(asdict(row)) for row in rows]

    def replace_messages(self, session_id: str, messages: Sequence[Mapping[str, Any]], *,
                         active_only: bool = False) -> int:
        self._guard_write()
        # ``active_only`` rewrites the active view and keeps the rest archived (§5's non-destructive read of the
        # flag); the destructive mode is the explicit opt-out.
        mode = ReplaceMode.PRESERVE_EXISTING_ARCHIVE if active_only else ReplaceMode.DESTRUCTIVE
        result = self._messages().replace_transcript(
            session_id, _message_batch(messages), mode)
        return len(result.rows)  # ``rows`` is the written id tuple; the count is what §5's callers budget on

    def clear_messages(self, session_id: str) -> None:
        self._guard_write()
        self._messages().clear_transcript(session_id)

    def deactivate_message(self, session_id: str, row_id: int) -> int:
        self._guard_write()
        return 1 if self._messages().deactivate_message(session_id, row_id) else 0

    def rewind_to_message(self, session_id: str, target_message_id: int) -> int:
        self._guard_write()
        # §5 rewinds by row id; the backend's unit is the user turn, so resolve the ordinal from the active view and
        # refuse an id that does not start one instead of guessing an off-by-one.
        ordinals = [int(row.id) for row in self._messages().read_transcript(
            session_id, TranscriptRead(view=TranscriptView.ACTIVE)) if row.role == "user"]
        if target_message_id not in ordinals:
            raise ValidationError(
                f"message {target_message_id} does not start a user turn in session {session_id!r}")
        result = self._messages().rewind_user_turn(session_id, ordinals.index(target_message_id))
        return int(result.rewound_count)

    def archive_and_compact(self, session_id: str, compacted_messages: Sequence[Mapping[str, Any]], *,
                            watermark_row_id: Optional[int] = None, carried_tail_count: int = 0) -> int:
        self._guard_write()
        result = self._messages().compact(
            session_id,
            _message_batch(compacted_messages),
            watermark=None if watermark_row_id is None else Watermark(last_active=MessageId(watermark_row_id)),
            carried_tail_count=carried_tail_count,
        )
        return int(result.active_count)

    def latest_message_row_id(self, session_id: str, role: str = "user", offset: int = 0) -> Optional[int]:
        row_id = self._messages().latest_row_id(session_id, role=role, offset=offset)
        return None if row_id is None else int(row_id)

    def message_count(self, session_id: Optional[str] = None) -> int:
        repository = self._messages()
        return int(repository.count_all()) if session_id is None else int(repository.display_count(session_id))

    def conversation_revision(self, session_id: str, *, include_ancestors: bool = False
                              ) -> tuple[int, Optional[int]]:
        revision = self._messages().conversation_revision(
            session_id, include_lineage=include_ancestors)
        return int(revision.transcript_revision), revision.max_active_id

    # ── §6 search ────────────────────────────────────────────────────────────────────────────────────────────

    def search_messages(self, query: str, *, session_ids: Optional[Sequence[str]] = None, limit: int = 50,
                        offset: int = 0, source: Optional[str] = None) -> list[dict[str, Any]]:
        if not query or not query.strip():
            return []
        if limit <= 0:
            raise ValidationError("limit must be positive")
        hits = self._store.search.search_messages(
            query,
            session_ids=session_ids,
            source_filter=(source,) if source is not None else None,
            limit=limit,
            offset=offset,
        )
        return [_search_hit(hit) for hit in hits]

    def search_sessions(self, query: str, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        if not query or not query.strip():
            return []
        # ``search_text`` only filters on the recency-ordered listing path — the SQL filter lives in the
        # ``order_by_last_active`` chain CTE, and on the ``started_at`` path the needle is ignored entirely, so a
        # nonsense query came back as "every session". The docstring's order is the one the filter needs.
        entries = self._store.sessions.list_sessions(
            SessionQuery(search_text=query, order=SessionOrder.LAST_ACTIVE),
            SessionWindow(limit=limit, offset=offset))
        return [entry.as_list_row() for entry in entries]

    # ── §7 usage ─────────────────────────────────────────────────────────────────────────────────────────────

    def record_model_usage(self, session_id: str, usage: Mapping[str, Any]) -> None:
        self._guard_write()
        allowed = set(UsageDelta.__dataclass_fields__)
        unknown = set(usage) - allowed - {"tokens"}
        if unknown:
            raise ValidationError(f"unknown usage fields: {', '.join(sorted(unknown))}")
        fields = dict(usage)
        tokens = fields.get("tokens")
        if tokens is None:
            fields["tokens"] = TokenCounts()
        elif isinstance(tokens, Mapping):
            fields["tokens"] = TokenCounts(**tokens)
        self._store.usage.queue_usage(session_id, UsageDelta(**fields))

    def get_session_usage(self, session_id: str) -> Optional[dict[str, Any]]:
        row = self.get_session(session_id)
        if row is None:
            return None
        return {
            "input_tokens": row.get("input_tokens", 0),
            "output_tokens": row.get("output_tokens", 0),
            "cache_read_tokens": row.get("cache_read_tokens", 0),
            "cache_write_tokens": row.get("cache_write_tokens", 0),
            "reasoning_tokens": row.get("reasoning_tokens", 0),
            "api_call_count": row.get("api_call_count", 0),
            "estimated_cost_usd": row.get("estimated_cost_usd"),
            "actual_cost_usd": row.get("actual_cost_usd"),
            "cost_status": row.get("cost_status"),
        }

    def aggregate_usage(self, *, source: Optional[str] = None, since: Optional[float] = None,
                        until: Optional[float] = None,
                        group_by: Sequence[str] = ("model", "provider")) -> dict[str, Any]:
        groupings = tuple(group_by)
        if not groupings:
            raise ValidationError("group_by must name at least one of: model, provider, route, day, session")
        unknown = set(groupings) - {"model", "provider", "route", "day", "session"}
        if unknown:
            raise ValidationError(f"unknown usage grouping: {', '.join(sorted(unknown))}")
        if source is not None:
            # The analytics layer rolls up by model/provider/route/day/session and none of those rows carries
            # ``source``, so a per-source answer cannot be produced without re-counting tokens here. Echoing the
            # parameter unapplied would hand a caller another source's numbers, which §1/§3 forbid — refuse
            # instead of answering a question that was not asked.
            raise CapabilityUnsupported(
                "aggregate_usage(source=...) is unsupported: usage rollups carry no source dimension")
        started_after = float(since) if since is not None else 0.0
        analytics = self._store.usage_analytics

        rows: list[dict[str, Any]] = []
        if "session" in groupings:
            totals = analytics.session_usage_totals(started_after=started_after)
            rows.extend(_usage_rows(totals, "session"))
        if "model" in groupings:
            rows.extend(_usage_rows(analytics.session_usage_by_model(started_after=started_after), "model"))
        if "route" in groupings or "provider" in groupings:
            for row in analytics.session_usage_by_route(started_after=started_after):
                decoded = dict(row)
                # A route row carries the provider it billed through; ``provider`` is that column, not a scan.
                if "provider" in groupings:
                    decoded = {**decoded, "grouping": "provider",
                               "key": decoded.get("billing_provider") or decoded.get("provider")}
                else:
                    decoded["grouping"] = "route"
                rows.append(decoded)
        if "day" in groupings:
            rows.extend(_usage_rows(analytics.daily_usage(started_after=started_after), "day"))
        if until is not None:
            rows = [row for row in rows
                    if row.get("last_started_at") is None or float(row["last_started_at"]) <= until]
        return {"source": source, "since": since, "until": until, "group_by": list(groupings), "rows": rows}

    # ── §8 compression and lineage ───────────────────────────────────────────────────────────────────────────

    def try_acquire_compression_lock(self, session_id: str, holder: str,
                                     ttl_seconds: float = 300.0) -> bool:
        self._guard_write()
        return bool(self._store.coordination.try_acquire_compression_lock(
            session_id=session_id, holder=holder, ttl_seconds=ttl_seconds))

    def release_compression_lock(self, session_id: str, holder: str) -> None:
        self._guard_write()
        # §8: a mismatched holder is a no-op. The backend's release already only removes the holder's own row.
        self._store.coordination.release_compression_lock(session_id=session_id, holder=holder)

    def try_acquire_turn_lease(self, session_id: str, holder: str, ttl_seconds: float = 300.0) -> bool:
        self._guard_write()
        return bool(self._store.coordination.try_acquire_turn_lease(
            session_id=session_id, holder=holder, ttl_seconds=ttl_seconds))

    def release_turn_lease(self, session_id: str, holder: str) -> None:
        self._guard_write()
        self._store.coordination.release_turn_lease(session_id=session_id, holder=holder)

    def publish_compression_child(self, parent_session_id: str, child_session_id: str, *,
                                  handoff: Sequence[Mapping[str, Any]] = (), source: str = "compression",
                                  model: Optional[str] = None,
                                  watermark_row_id: Optional[int] = None,
                                  lock_holder: Optional[str] = None) -> int:
        self._guard_write()
        if not child_session_id:
            raise ValidationError("child_session_id must not be empty")
        child = CompressionChild(session_id=SessionId(child_session_id), source=source, model=model)
        stamps = self._store.lineage.publish_compression_child(
            parent_session_id,
            child,
            [_new_message(m) for m in handoff],
            compression_lock_holder=lock_holder,
            require_compression_lease=lock_holder is not None,
            watermark=None if watermark_row_id is None else MessageId(watermark_row_id),
        )
        return len(stamps)

    def find_live_compression_child(self, parent_session_id: str) -> Optional[dict[str, Any]]:
        tip = self._store.lineage.tip(parent_session_id)
        if tip is None or str(tip) == parent_session_id:
            return None
        row = self.get_session(str(tip))
        if row is None or row.get("ended_at") is not None:
            return None
        return row

    def compression_chain(self, session_id: str) -> list[str]:
        return [str(sid) for sid in self._store.lineage.chain(session_id)]

    def compression_tip(self, session_id: str) -> Optional[str]:
        # ``tip`` answers with the session itself when nothing continues it, which is the only ``None`` case here.
        tip = self._store.lineage.tip(session_id)
        return None if not tip else str(tip)

    # ── §9 routing, identity, heartbeats ─────────────────────────────────────────────────────────────────────

    def save_routing_entry(self, scope: str, session_key: str, entry: Mapping[str, Any]) -> None:
        self._guard_write()
        if not session_key:
            raise ValidationError("session_key must not be empty")
        self._store.routing.upsert_routing_entry(
            str(session_key), json.dumps(_jsonable(dict(entry))), routing_scope=scope)

    def replace_routing_entries(self, scope: str, entries: Mapping[str, Mapping[str, Any]]) -> set[str]:
        self._guard_write()
        removed = self._store.routing.replace_routing_entries(
            {str(key): json.dumps(_jsonable(dict(value))) for key, value in entries.items()},
            routing_scope=scope)
        return {str(key) for key in removed}

    def load_routing_entries(self, scope: str = "") -> dict[str, dict[str, Any]]:
        raw = self._store.routing.load_routing_entries(routing_scope=scope)
        entries: dict[str, dict[str, Any]] = {}
        for key, value in raw.items():
            try:
                decoded = json.loads(value) if isinstance(value, str) else dict(value)
            except (TypeError, ValueError):
                _log.debug("skipping unreadable routing entry %r", key)
                continue
            if isinstance(decoded, Mapping):
                entries[str(key)] = dict(decoded)
        return entries

    def find_latest_session_for_peer(self, source: str, session_key: str) -> Optional[dict[str, Any]]:
        found = self._store.routing.latest_session_for_peer(source=source, session_key=session_key)
        if found is None:
            return None
        record = getattr(found, "session", found)
        return dict(record.as_session_row()) if hasattr(record, "as_session_row") else dict(record)

    def next_conversation_generation(self, source: str, session_key: str) -> int:
        self._guard_write()
        return int(self._messages().next_conversation_generation(source, session_key))

    def register_backend_heartbeat(self, backend_id: str, pid: int, profile: str = "", host: str = "",
                                   *, started_at: Optional[float] = None) -> None:
        self._guard_write()
        if not backend_id:
            raise ValidationError("backend_id must not be empty")
        self._store.maintenance.register_backend_heartbeat(
            backend_id=backend_id,
            pid=int(pid),
            started_at=float(started_at if started_at is not None else time.time()),
            profile=profile,
            host=host,
        )

    def prune_stale_heartbeats(self, max_age_seconds: float) -> list[str]:
        self._guard_write()
        if max_age_seconds <= 0:
            raise ValidationError("max_age_seconds must be positive")
        return [str(bid) for bid in self._store.maintenance.prune_stale_heartbeats(max_age_seconds)]

    # ── §10 portability ──────────────────────────────────────────────────────────────────────────────────────

    def export_session(self, session_id: str, *, include_compacted: bool = False) -> Optional[dict[str, Any]]:
        export = self._store.maintenance.export_session(
            session_id, include_compacted=include_compacted)
        return None if export is None else _export_payload(export)

    def export_session_lineage(self, session_id: str, *, include_compacted: bool = False
                               ) -> Optional[dict[str, Any]]:
        export = self._store.maintenance.export_session_lineage(
            session_id, include_compacted=include_compacted)
        if export is None:
            return None
        return _jsonable({
            "lineage_session_ids": [str(sid) for sid in export.lineage_session_ids],
            "message_count": export.message_count,
            "segments": [_export_payload(segment) for segment in export.segments],
            "messages": [dict(asdict(message)) for message in export.messages],
        })

    def export_all(self, *, source: Optional[str] = None, include_compacted: bool = False
                   ) -> list[dict[str, Any]]:
        exports = self._store.maintenance.export_all(
            source=source, include_compacted=include_compacted)
        if len(exports) > _MAX_EXPORT_SESSIONS:
            raise ValidationError(
                f"export would contain {len(exports)} sessions, over the {_MAX_EXPORT_SESSIONS} cap")
        total_messages = 0
        total_bytes = 0
        payloads: list[dict[str, Any]] = []
        for export in exports:
            if len(export.messages) > _MAX_EXPORT_MESSAGES_PER_SESSION:
                raise ValidationError(
                    f"session {export.session.id!r} has {len(export.messages)} messages, over the "
                    f"{_MAX_EXPORT_MESSAGES_PER_SESSION} per-session cap")
            payload = _export_payload(export)
            size = len(json.dumps(payload, default=_json_default))
            if size > _MAX_EXPORT_BYTES_PER_SESSION:
                raise ValidationError(
                    f"session {export.session.id!r} exports to {size} bytes, over the "
                    f"{_MAX_EXPORT_BYTES_PER_SESSION} per-session cap")
            total_messages += len(export.messages)
            total_bytes += size
            payloads.append(payload)
        if total_messages > _MAX_EXPORT_MESSAGES_TOTAL:
            raise ValidationError(
                f"export would contain {total_messages} messages, over the {_MAX_EXPORT_MESSAGES_TOTAL} cap")
        if total_bytes > _MAX_EXPORT_BYTES_TOTAL:
            raise ValidationError(
                f"export would be {total_bytes} bytes, over the {_MAX_EXPORT_BYTES_TOTAL} cap")
        return payloads

    def import_sessions(self, sessions: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        self._guard_write()
        if not sessions:
            return {"imported": 0, "skipped": 0, "errors": []}
        payloads = _mapping_batch(sessions, label="sessions")
        result = self._store.maintenance.import_sessions([_jsonable(dict(s)) for s in payloads])
        return {
            "imported": int(result.imported),
            "skipped": int(result.skipped),
            "dropped": int(result.detached),
            "imported_ids": [str(sid) for sid in result.imported_ids],
            "skipped_ids": [str(sid) for sid in result.skipped_ids],
            "errors": [dict(error) for error in result.errors],
        }

    def adopt_lineage_from(self, donor_store: ConversationStore, session_id: str, *,
                           retire_donor: bool = True) -> dict[str, Any]:
        self._guard_write()
        if donor_store is self:
            raise ValidationError("a store cannot adopt a lineage from itself")
        payload = donor_store.export_session_lineage(session_id)
        if payload is None:
            raise NotFoundError("session", session_id)
        segments = payload["segments"]
        # One import transaction: the whole lineage lands or none of it does. The donor is retired only after the
        # import reports no errors, so a refused import never destroys the only copy.
        result = self.import_sessions(segments)
        if retire_donor and not result["errors"]:
            media_root = getattr(donor_store, "_media_root", None)
            for segment_id in payload["lineage_session_ids"]:
                try:
                    if media_root is not None:
                        donor_store.delete_session(segment_id, cascade_delegates=False)
                except NotFoundError:
                    continue
        return result

    # ── §11 maintenance ─────────────────────────────────────────────────────────────────────────────────────

    def prune_sessions(self, *, older_than_days: Optional[float] = None, source: Optional[str] = None,
                       criteria: PruneCriteria | Mapping[str, Any] | None = None) -> int:
        self._guard_write()
        if isinstance(criteria, Mapping):
            unknown = set(criteria) - set(PruneCriteria.__dataclass_fields__)
            if unknown:
                raise ValidationError(f"unknown prune criteria: {', '.join(sorted(unknown))}")
            criteria = PruneCriteria(**criteria)
        if older_than_days is not None and older_than_days <= 0:
            raise ValidationError("older_than_days must be positive")
        kwargs: dict[str, Any] = {"media_root": self._media_root()}
        if criteria is not None:
            kwargs["criteria"] = criteria
            # An explicit criteria set decides what is prunable; the backend's 90-day default must not narrow it.
            kwargs["older_than_days"] = older_than_days
        else:
            # No criteria: the age bound is the only guard against pruning the entire store, so keep the backend's
            # default rather than passing None (which means "no age filter at all").
            kwargs["older_than_days"] = older_than_days if older_than_days is not None else 90.0
        if source is not None:
            kwargs["source"] = source
        result = self._store.maintenance.prune_sessions(**kwargs)
        return int(result.count)

    def archive_stale_sessions(self, idle_days: float, *, exclude_pinned: bool = True) -> int:
        self._guard_write()
        if idle_days <= 0:
            raise ValidationError("idle_days must be positive")
        candidates = self._store.maintenance.list_idle_archive_candidates(
            idle_days, exclude_pinned=exclude_pinned)
        archived = 0
        for session_id in candidates:
            if self._store.sessions.set_archived(str(session_id), True).changed:
                archived += 1
        return archived

    def vacuum(self) -> int:
        self._guard_write()
        before = self.logical_size_bytes() or 0
        # ``open_store_admin`` defaults to read-only, and a read-only admin refuses ``vacuum`` (§11 needs the bytes
        # back, so this is the one place that opens a writable door). Drop the cached read handle first: a reader
        # holding an open transaction makes SQLite refuse the rebuild.
        from persistence_assembly import open_store_admin

        self._admin = None
        admin: Any = open_store_admin(self._db_path, read_only=False)
        if not callable(getattr(admin, "vacuum", None)):
            raise PermanentStoreError(f"no writable store admin for {self._db_path}; cannot reclaim space")
        admin.vacuum()
        self._health = None
        after = self.logical_size_bytes() or 0
        return max(0, before - after)

    def logical_size_bytes(self) -> Optional[int]:
        self._guard_open()
        try:
            return int(self._admin_door().logical_size_bytes())
        except Exception as exc:  # health: allow BLE001 -- §11 types this as int|None, not a failure
            _log.debug("logical_size_bytes unavailable: %s", exc)
            return None

    def sweep_orphaned_sessions(self, **bounds: Any) -> int:
        self._guard_write()
        if "max_idle_seconds" not in bounds:
            raise ValidationError("max_idle_seconds is required")
        removed = self._store.maintenance.sweep_orphaned_sessions(**bounds)
        return len(removed)

    # ── sibling authority surface ────────────────────────────────────────────────────────────────────────────

    def runtime_store(self) -> RuntimeStore:
        self._guard_open()
        return _WorkerRuntimeStore(self._store.worker_executions)

    # @@ASYNC_TWINS@@
    # Every method above has an ``a``-prefixed twin on this handle's own executor. They are written out rather than
    # generated so ``inspect.signature``, grep and a static checker all see the same contract the sync half declares.

    async def aclose(self) -> None:
        # Direct, not through the executor: ``close`` shuts that executor down, and a job cannot await its own
        # shutdown.
        self.close()

    async def ahealth(self) -> StoreHealth:
        return await self._run("health")

    async def aschema_version(self) -> int:
        return await self._run("schema_version")

    async def aread_only(self) -> bool:
        return await self._run("read_only")

    async def acreate_session(self, session_id: str, source: str, **fields: Any) -> str:
        return await self._run("create_session", session_id, source, **fields)

    async def aensure_session(self, session_id: str, source: str = "unknown", **fields: Any) -> str:
        return await self._run("ensure_session", session_id, source, **fields)

    async def aget_session(self, session_id: str) -> Optional[dict[str, Any]]:
        return await self._run("get_session", session_id)

    async def alist_sessions(self, *, source: Optional[str] = None, include_archived: bool = False,
                             older_than: Optional[float] = None, limit: Optional[int] = None,
                             offset: int = 0, order: str = "started_desc", **filters: Any
                             ) -> list[dict[str, Any]]:
        return await self._run("list_sessions", source=source, include_archived=include_archived,
                               older_than=older_than, limit=limit, offset=offset, order=order, **filters)

    async def alist_sessions_rich(self, **kwargs: Any) -> list[dict[str, Any]]:
        return await self._run("list_sessions_rich", **kwargs)

    async def alist_gateway_sessions(self, *, platform: Optional[str] = None,
                                     active_only: bool = True) -> list[dict[str, Any]]:
        return await self._run("list_gateway_sessions", platform=platform, active_only=active_only)

    async def aend_session(self, session_id: str, reason: str = "ended") -> None:
        await self._run("end_session", session_id, reason)

    async def adelete_session(self, session_id: str, *, cascade_delegates: bool = True) -> list[str]:
        return await self._run("delete_session", session_id, cascade_delegates=cascade_delegates)

    async def aset_title(self, session_id: str, title: Optional[str],
                         source: Optional[str] = None) -> bool:
        return await self._run("set_title", session_id, title, source)

    async def aset_expiry_finalized(self, session_id: str, finalized: bool = True) -> bool:
        return await self._run("set_expiry_finalized", session_id, finalized)

    async def astamp_activity(self, session_id: str, description: Optional[str] = None,
                              provenance: Optional[str] = None, *, at: Optional[float] = None) -> None:
        await self._run("stamp_activity", session_id, description, provenance, at=at)

    async def afind_session_by_origin(self, platform: str, chat_id: str, thread_id: Optional[str] = None,
                                      user_id: Optional[str] = None) -> Optional[str]:
        return await self._run("find_session_by_origin", platform, chat_id, thread_id, user_id)

    async def aappend_message(self, session_id: str, message: Mapping[str, Any]) -> int:
        return await self._run("append_message", session_id, message)

    async def aappend_messages(self, session_id: str,
                               messages: Sequence[Mapping[str, Any]]) -> list[int]:
        return await self._run("append_messages", session_id, messages)

    async def aget_messages(self, session_id: str, *, include_inactive: bool = False,
                            include_compacted: bool = False, around: Optional[int] = None,
                            window: Optional[int] = None, limit: Optional[int] = None,
                            offset: int = 0) -> list[dict[str, Any]]:
        return await self._run("get_messages", session_id, include_inactive=include_inactive,
                               include_compacted=include_compacted, around=around, window=window,
                               limit=limit, offset=offset)

    async def aget_messages_as_conversation(self, session_id: str, *, include_ancestors: bool = False
                                            ) -> list[dict[str, Any]]:
        return await self._run("get_messages_as_conversation", session_id,
                               include_ancestors=include_ancestors)

    async def areplace_messages(self, session_id: str, messages: Sequence[Mapping[str, Any]], *,
                                active_only: bool = False) -> int:
        return await self._run("replace_messages", session_id, messages, active_only=active_only)

    async def aclear_messages(self, session_id: str) -> None:
        await self._run("clear_messages", session_id)

    async def adeactivate_message(self, session_id: str, row_id: int) -> int:
        return await self._run("deactivate_message", session_id, row_id)

    async def arewind_to_message(self, session_id: str, target_message_id: int) -> int:
        return await self._run("rewind_to_message", session_id, target_message_id)

    async def aarchive_and_compact(self, session_id: str,
                                   compacted_messages: Sequence[Mapping[str, Any]], *,
                                   watermark_row_id: Optional[int] = None,
                                   carried_tail_count: int = 0) -> int:
        return await self._run("archive_and_compact", session_id, compacted_messages,
                               watermark_row_id=watermark_row_id, carried_tail_count=carried_tail_count)

    async def alatest_message_row_id(self, session_id: str, role: str = "user",
                                     offset: int = 0) -> Optional[int]:
        return await self._run("latest_message_row_id", session_id, role, offset)

    async def amessage_count(self, session_id: Optional[str] = None) -> int:
        return await self._run("message_count", session_id)

    async def aconversation_revision(self, session_id: str, *, include_ancestors: bool = False
                                     ) -> tuple[int, Optional[int]]:
        return await self._run("conversation_revision", session_id,
                               include_ancestors=include_ancestors)

    async def asearch_messages(self, query: str, *, session_ids: Optional[Sequence[str]] = None,
                               limit: int = 50, offset: int = 0,
                               source: Optional[str] = None) -> list[dict[str, Any]]:
        return await self._run("search_messages", query, session_ids=session_ids, limit=limit,
                               offset=offset, source=source)

    async def asearch_sessions(self, query: str, *, limit: int = 50,
                               offset: int = 0) -> list[dict[str, Any]]:
        return await self._run("search_sessions", query, limit=limit, offset=offset)

    async def arecord_model_usage(self, session_id: str, usage: Mapping[str, Any]) -> None:
        await self._run("record_model_usage", session_id, usage)

    async def aget_session_usage(self, session_id: str) -> Optional[dict[str, Any]]:
        return await self._run("get_session_usage", session_id)

    async def aaggregate_usage(self, *, source: Optional[str] = None, since: Optional[float] = None,
                               until: Optional[float] = None,
                               group_by: Sequence[str] = ("model", "provider")) -> dict[str, Any]:
        return await self._run("aggregate_usage", source=source, since=since, until=until,
                               group_by=group_by)

    async def atry_acquire_compression_lock(self, session_id: str, holder: str,
                                            ttl_seconds: float = 300.0) -> bool:
        return await self._run("try_acquire_compression_lock", session_id, holder,
                               ttl_seconds=ttl_seconds)

    async def arelease_compression_lock(self, session_id: str, holder: str) -> None:
        await self._run("release_compression_lock", session_id, holder)

    async def atry_acquire_turn_lease(self, session_id: str, holder: str,
                                      ttl_seconds: float = 300.0) -> bool:
        return await self._run("try_acquire_turn_lease", session_id, holder, ttl_seconds=ttl_seconds)

    async def arelease_turn_lease(self, session_id: str, holder: str) -> None:
        await self._run("release_turn_lease", session_id, holder)

    async def apublish_compression_child(self, parent_session_id: str, child_session_id: str, *,
                                         handoff: Sequence[Mapping[str, Any]] = (),
                                         source: str = "compression", model: Optional[str] = None,
                                         watermark_row_id: Optional[int] = None,
                                         lock_holder: Optional[str] = None) -> int:
        return await self._run("publish_compression_child", parent_session_id, child_session_id,
                               handoff=handoff, source=source, model=model,
                               watermark_row_id=watermark_row_id, lock_holder=lock_holder)

    async def afind_live_compression_child(self, parent_session_id: str) -> Optional[dict[str, Any]]:
        return await self._run("find_live_compression_child", parent_session_id)

    async def acompression_chain(self, session_id: str) -> list[str]:
        return await self._run("compression_chain", session_id)

    async def acompression_tip(self, session_id: str) -> Optional[str]:
        return await self._run("compression_tip", session_id)

    async def asave_routing_entry(self, scope: str, session_key: str,
                                  entry: Mapping[str, Any]) -> None:
        await self._run("save_routing_entry", scope, session_key, entry)

    async def areplace_routing_entries(self, scope: str,
                                       entries: Mapping[str, Mapping[str, Any]]) -> set[str]:
        return await self._run("replace_routing_entries", scope, entries)

    async def aload_routing_entries(self, scope: str = "") -> dict[str, dict[str, Any]]:
        return await self._run("load_routing_entries", scope)

    async def afind_latest_session_for_peer(self, source: str,
                                           session_key: str) -> Optional[dict[str, Any]]:
        return await self._run("find_latest_session_for_peer", source, session_key)

    async def anext_conversation_generation(self, source: str, session_key: str) -> int:
        return await self._run("next_conversation_generation", source, session_key)

    async def aregister_backend_heartbeat(self, backend_id: str, pid: int, profile: str = "",
                                          host: str = "", *,
                                          started_at: Optional[float] = None) -> None:
        await self._run("register_backend_heartbeat", backend_id, pid, profile, host,
                        started_at=started_at)

    async def aprune_stale_heartbeats(self, max_age_seconds: float) -> list[str]:
        return await self._run("prune_stale_heartbeats", max_age_seconds)

    async def aexport_session(self, session_id: str, *,
                              include_compacted: bool = False) -> Optional[dict[str, Any]]:
        return await self._run("export_session", session_id, include_compacted=include_compacted)

    async def aexport_session_lineage(self, session_id: str, *,
                                      include_compacted: bool = False) -> Optional[dict[str, Any]]:
        return await self._run("export_session_lineage", session_id,
                               include_compacted=include_compacted)

    async def aexport_all(self, *, source: Optional[str] = None,
                          include_compacted: bool = False) -> list[dict[str, Any]]:
        return await self._run("export_all", source=source, include_compacted=include_compacted)

    async def aimport_sessions(self, sessions: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        return await self._run("import_sessions", sessions)

    async def aadopt_lineage_from(self, donor_store: ConversationStore, session_id: str, *,
                                  retire_donor: bool = True) -> dict[str, Any]:
        return await self._run("adopt_lineage_from", donor_store, session_id,
                               retire_donor=retire_donor)

    async def aprune_sessions(self, *, older_than_days: Optional[float] = None,
                              source: Optional[str] = None,
                              criteria: PruneCriteria | Mapping[str, Any] | None = None) -> int:
        return await self._run("prune_sessions", older_than_days=older_than_days, source=source,
                               criteria=criteria)

    async def aarchive_stale_sessions(self, idle_days: float, *,
                                      exclude_pinned: bool = True) -> int:
        return await self._run("archive_stale_sessions", idle_days, exclude_pinned=exclude_pinned)

    async def avacuum(self) -> int:
        return await self._run("vacuum")

    async def alogical_size_bytes(self) -> Optional[int]:
        return await self._run("logical_size_bytes")

    async def asweep_orphaned_sessions(self, **bounds: Any) -> int:
        return await self._run("sweep_orphaned_sessions", **bounds)

    async def aruntime_store(self) -> RuntimeStore:
        return await self._run("runtime_store")

    def __enter__(self) -> SqliteConversationStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __repr__(self) -> str:
        state = "closed" if self._closed else ("read-only" if self._read_only else "read-write")
        return f"<SqliteConversationStore {self._db_path} {state}>"


#: Static conformance gate. ``SqliteConversationStore`` deliberately does not *inherit* the protocol — inheriting
#: would give every unimplemented method the protocol's ``...`` body, turning a missing method into a silent
#: ``return None`` instead of an error. This assignment gets the same guarantee from the type checker (``ty`` fails
#: here when a contract member is missing or its signature drifts) while keeping the class honest at runtime.
#: Verified with teeth: deleting ``message_count`` from the class makes ``ty check hermes_state_store.py`` fail with
#: ``no attribute 'message_count'`` on the line below.
if TYPE_CHECKING:
    _CONFORMS_TO_CONTRACT: type[ConversationStore] = SqliteConversationStore
    _CONTRACT_TWIN: ConversationStore = SqliteConversationStore("unused")  # constructor shape, too


class _WorkerRuntimeStore:
    """``RuntimeStore`` over the backend's worker-execution authority (a thin, typed view of the same writer)."""

    def __init__(self, repository: Any) -> None:
        self._repository = repository

    def adopt(self, *, epoch: Any, execution_id: Any, session_id: Any, generation: Any,
              adoption_secret: str) -> Any:
        return self._repository.adopt(
            epoch=epoch, execution_id=execution_id, session_id=session_id,
            generation=generation, adoption_secret=adoption_secret)

    def has_live_worker(self) -> bool:
        return bool(self._repository.has_live_worker())


#: ``_DEFAULT_PAGE`` is the backend's own default page; ``_SCAN_LIMIT`` is the widest page this module asks for when a
#: post-filter (``older_than``) has to trim inside Python.
_DEFAULT_PAGE = 20
_SCAN_LIMIT = 1_000


def open_conversation_store(db_path: str | Path, *, read_only: bool = False, create: bool = True,
                            ) -> ConversationStore:
    """Open the contract handle for one profile's store.

    ``create=False`` with a missing file raises :class:`NotFoundError`; ``read_only=True`` yields a reader that refuses
    every write and never migrates the file it reads.
    """
    return SqliteConversationStore(db_path, read_only=read_only, create=create)


#: §2's other spelling for the same factory; the contract's examples use both.
open_store = open_conversation_store


def conversation_store(*, profile: Optional[str] = None, home: str | Path | None = None,
                       read_only: bool = False,
                       create: bool = True) -> ConversationStore:
    """Open the contract handle for a profile without spelling out where its store lives.

    ``profile``/``home`` resolve exactly like :func:`persistence_assembly.profile_scope` — a named profile, a profile
    home, or else the process home. Resolving the path *here* is the point of the door: the layout is a persistence
    detail, and the two callers this migration moved off ``open_persistence`` were each rebuilding
    ``<home>/state.db`` by hand, which is one layout rename away from reading a different file than the writer.

    ``read_only=True`` with ``create=True`` (the default) still refuses a missing file with :class:`NotFoundError`
    instead of creating an empty store under a reader — says the same thing ``open_persistence_reader`` says, in the
    contract's own vocabulary, so a caller can tell "no store yet" from "store is corrupt".

    Cost, measured on this checkout (20 read-only open+list+close cycles against a profile whose writer was held live
    by another process): median 0.9 ms, max 1.2 ms, first call 99 ms while the modules warm. The live reader never
    blocked on the writer claim — the three concurrent reads took 99 ms / 2 ms / 2 ms — which is what makes this door
    safe on ``hermes status`` and on the channel directory, both of which run beside a live gateway.
    """
    from persistence_assembly import profile_scope, store_location

    path = store_location(profile_scope(profile, home=Path(home) if home is not None else None))
    if path is None:
        raise StoreUnavailable("this profile's backend keeps no store file")
    return open_conversation_store(path, read_only=read_only, create=create)


# ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
# Shaping helpers
# ─────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _enum(cls: Any, value: str, label: str) -> Any:
    try:
        return cls(value)
    except ValueError as exc:
        allowed = ", ".join(member.value for member in cls)
        raise ValidationError(f"unknown {label} {value!r}; expected one of: {allowed}") from exc


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, Path):
        return str(obj)
    raise TypeError(f"{type(obj).__name__} is not JSON serializable")


def _jsonable(value: Any) -> Any:
    """Round-trip through JSON so importers see exactly the payload they document.

    Exported rows are dataclasses with ``Enum`` leaves (``RowVisibility``); ``import_sessions`` validates "JSON
    serializable" before writing, so the conversion belongs here, once, rather than in every caller.
    """
    return json.loads(json.dumps(value, default=_json_default))


def _new_message(payload: Mapping[str, Any]) -> NewMessage:
    # ``NewMessage`` is a dataclass: handed a half-built mapping it raises ``TypeError``, and handed a non-mapping
    # it raises ``AttributeError`` on ``.get``. Both escape §3's Hermes-only error surface, so the shape is
    # validated here — a malformed message is a ``ValidationError``, whatever shape of wrong it is.
    if not isinstance(payload, Mapping):
        raise ValidationError(f"a message must be a mapping, not {type(payload).__name__}")
    if not payload.get("role"):
        raise ValidationError("a message needs a role")
    unknown = set(payload) - set(NewMessage.__dataclass_fields__)
    if unknown:
        raise ValidationError(f"unknown message fields: {', '.join(sorted(unknown))}")
    missing = [field.name for field in fields(NewMessage)
               if field.name not in payload
               and field.default is MISSING and field.default_factory is MISSING]
    if missing:
        raise ValidationError(f"missing message fields: {', '.join(missing)}")
    return NewMessage(**dict(payload))


def _mapping_batch(items: Any, *, label: str) -> list[Any]:
    """Coerce a caller-supplied batch into an iterable of mappings, refusing anything else as a ``ValidationError``.

    Iterating a bad batch directly raised ``TypeError`` (``'function' object is not iterable``) — a caller's mistake
    arriving as a Python error instead of a Hermes one (§1.3). Strings are iterable too, so they are refused
    explicitly rather than walked character by character.
    """
    if isinstance(items, (str, bytes)) or not isinstance(items, Iterable):
        raise ValidationError(f"{label} must be an iterable of mappings, not {type(items).__name__}")
    return list(items)


def _message_batch(messages: Any) -> list[Any]:
    return [_new_message(message) for message in _mapping_batch(messages, label="messages")]


def _transcript_row(row: Any) -> dict[str, Any]:
    data = asdict(row) if hasattr(row, "__dataclass_fields__") else dict(row)
    visibility = data.get("visibility")
    if isinstance(visibility, Enum):
        data["visibility"] = visibility.value
    return data


def _search_hit(hit: Any) -> dict[str, Any]:
    return {
        "message_id": hit.message_id,
        "session_id": str(hit.session_id),
        "role": hit.role,
        "snippet": hit.snippet,
        "timestamp": hit.timestamp,
        "tool_name": hit.tool_name,
        "source": hit.source,
        "model": hit.model,
        "session_started": hit.session_started,
        "context": [{"role": ctx.role, "content": ctx.content} for ctx in (hit.context or ())],
    }


def _usage_rows(payload: Any, grouping: str) -> list[dict[str, Any]]:
    if isinstance(payload, Mapping):
        return [{**dict(payload), "grouping": grouping}]
    return [{**dict(row), "grouping": grouping} for row in payload or ()]


def _export_payload(export: Any) -> dict[str, Any]:
    """One exported segment as a dict ``import_sessions`` accepts: the session's columns plus its messages."""
    payload = _jsonable(asdict(export.session))
    payload["messages"] = [_jsonable(asdict(message)) for message in export.messages]
    return payload
