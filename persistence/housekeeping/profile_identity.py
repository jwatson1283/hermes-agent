"""Profile identity lifecycle contract.

A profile is an identity inside a store. The store carries that identity in two shapes: the ``agent:<profile>:`` KEY NAMESPACE on session keys (sessions, gateway routing entries, delivery obligations, topic bindings, the route and entry key of API binding and local creation receipts) and OWNER TAGS on rows (``sessions.profile_name``, ``gateway_heartbeats.profile``, ``delivery_obligations.adapter_profile``, the telegram topic tables' ``profile_name``), plus the ``profile`` field of stored origin payloads (session origins, routing payloads, receipt entries). A receipt's ``profile_id`` is the home that minted it and is never rewritten. Renaming a profile rewrites every shape at once; deleting one purges its bookkeeping. A caller working on several stores (the routing home and the profile home, hermes_cli/profile_identity.py:128, :228; gateway/run_profile_reconcile.py:675-720) opens one handle per store and calls the verb on each.

One key namespace has a reserved form: an empty or ``default`` profile uses ``agent:main``, and a profile literally named ``main`` uses ``agent:main~`` (``~`` is outside the profile-id alphabet, so the marked form can never be another profile's id). The rule lives with the route resolver in :mod:`session_rules.route_entries`; this facade delegates to it so rebuilding the prefix from the name alone cannot drift back to ``agent:main:`` for a profile named ``main``.

Both verbs are one write transaction:

- Names are stripped. An empty name, or a rekey whose stripped names are equal, returns empty counts without touching the store. The built-in ``default`` profile is not refused here; the callers refuse it first.
- ``rekey_profile`` checks collisions BEFORE any write and fails the whole call with :class:`ProfileIdentityCollision` (a routing entry already stored under the target key in the same routing scope; a topic-mode or topic-binding row already owned by the target name for the same chat or thread). Matching is exact: :func:`profile_namespace` of the old name as a literal prefix, owner tags by equality, no case folding.
- ``purge_profile`` hard-deletes routing entries under the namespace, heartbeat rows and topic-mode rows by owner tag, and topic bindings by owner tag OR key namespace; it TERMINALIZES pending delivery obligations (``abandoned``, delivered history untouched) and never touches session rows.
- A facet whose table or column the store lacks (the lazily created telegram topic tables, the delivery ledger and its ``adapter_profile`` column) is skipped: its count is ``None`` and ``as_dict()`` leaves its key out.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, fields
from typing import Mapping, Optional, Protocol, runtime_checkable

from ..core.errors import Conflict

__all__ = [
    "ProfileIdentityCollision",
    "ProfileIdentityRepository",
    "ProfilePurgeCounts",
    "ProfileRekeyCounts",
    "profile_namespace",
    "rehome_text",
]

#: What may come right before a path: anything but a character of a longer path.
_START = r"(?<![\w.~-])"


def rehome_text(text: str, pairs: list[tuple[str, str]]) -> str:
    """*text* with each occurrence of a pair's old text replaced by its new one, in one pass, the
    longest match winning (a nested media directory, or a single file, is never split by its parent).
    An old text only matches where a path starts (``file://<old home>`` too), never inside a longer
    one (``/mnt/mirror<old home>/...`` stays). Nothing past a match is guessed at: a caller moving
    paths between separators names each file (see ``hermes_cli.profile_transfer_receive``)."""
    live = sorted(((old, new) for old, new in pairs if old in text), key=lambda pair: -len(pair[0]))
    if not live:
        return text
    targets = dict(live)
    pattern = re.compile(_START + "(?:" + "|".join(re.escape(old) for old, _new in live) + ")")
    return pattern.sub(lambda match: targets[match.group(0)], text)


def profile_namespace(profile: str) -> str:
    """The key namespace a profile owns, using the route resolver's reserved rule.

    ``agent:<profile>:`` over the stripped name, except the built-in ``default``/empty name
    (``agent:main``) and the profile literally named ``main`` (``agent:main~``): the marked form
    keeps a profile called ``main`` from sharing the default profile's namespace and sessions. The
    resolver owns the rule, so this facade cannot reintroduce a plain ``agent:main:`` for ``main``.
    """
    from session_rules.route_entries import _session_key_namespace
    return _session_key_namespace((profile or "").strip()) + ":"


class ProfileIdentityCollision(Conflict, ValueError):
    """A rekey target already holds the identity being moved; ``str`` is the collision text (``profile routing collision in scope ...`` or ``profile identity collision in <table>``)."""

    def __init__(self, new_name: str, message: str) -> None:
        super().__init__("profile", new_name)
        self.args = (message,)


def _present(counts: ProfileRekeyCounts | ProfilePurgeCounts) -> dict[str, int]:
    return {f.name: value for f in fields(counts) if (value := getattr(counts, f.name)) is not None}


@dataclass(frozen=True, slots=True)
class ProfileRekeyCounts:
    """Rows rewritten by one ``rekey_profile`` call; field names are the ``as_dict()`` keys, in the same order, ``None`` for a facet the store lacks."""

    sessions_profile_name: Optional[int] = None
    gateway_heartbeats_profile: Optional[int] = None
    sessions_session_key: Optional[int] = None
    sessions_origin_json: Optional[int] = None
    delivery_obligations_adapter_profile: Optional[int] = None
    delivery_obligations_session_key: Optional[int] = None
    telegram_dm_topic_mode_profile_name: Optional[int] = None
    telegram_dm_topic_bindings_profile_name: Optional[int] = None
    telegram_dm_topic_bindings_session_key: Optional[int] = None
    gateway_routing: Optional[int] = None
    api_binding_receipts: Optional[int] = None
    local_policy_receipts: Optional[int] = None

    def as_dict(self) -> dict[str, int]:
        """The count dict: one key per facet the store has."""
        return _present(self)


@dataclass(frozen=True, slots=True)
class ProfilePurgeCounts:
    """Rows settled by one ``purge_profile`` call; field names are the ``as_dict()`` keys, in the same order, ``None`` for a facet the store lacks."""

    gateway_routing: Optional[int] = None
    gateway_heartbeats: Optional[int] = None
    delivery_obligations: Optional[int] = None
    telegram_dm_topic_mode: Optional[int] = None
    telegram_dm_topic_bindings: Optional[int] = None
    api_binding_receipts: Optional[int] = None
    local_policy_receipts: Optional[int] = None

    def as_dict(self) -> dict[str, int]:
        """The count dict: one key per facet the store has."""
        return _present(self)


@runtime_checkable
class ProfileIdentityRepository(Protocol):
    """Profile identity rewrite and purge inside the handle's store."""

    def rekey_profile(self, old_name: str, new_name: str) -> ProfileRekeyCounts:
        """Rewrite ``old_name``'s identity to ``new_name`` in one write: owner tags (sessions, heartbeats, delivery obligations, topic tables), the ``agent:<old>:`` namespace on session keys (sessions, delivery obligations, topic bindings, routing entries with the payload's ``session_key``), and the ``profile`` field of session origins and routing payload origins. API binding and local creation receipts move too, each counted once when it changed: the top-level ``route`` and ``entry['session_key']`` leave the old namespace, ``entry['origin']['profile']`` names the new profile, and ``profile_id``, the ids and the lineage stay as stored; a receipt that does not decode as an object is left alone. Both receipt counts are present whenever the names are valid. Empty or equal stripped names return empty counts with no write. A collision raises ``ProfileIdentityCollision`` before anything is written. Idempotent: a repeated rename counts zero."""
        ...

    def purge_profile(self, profile: str) -> ProfilePurgeCounts:
        """Settle ``profile``'s identity in one write: delete its routing entries (every routing scope), heartbeat rows, topic-mode rows and topic bindings (owner tag OR key namespace), API binding and local creation receipts under its namespace, mark its non-terminal delivery obligations ``abandoned``; never touch session rows. An empty stripped name returns empty counts with no write. Idempotent: a second purge counts zero."""
        ...
