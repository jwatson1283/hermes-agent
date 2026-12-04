"""Fixtures for the ``ConversationStore`` contract suite.

The subject under test is the *public* store — :func:`hermes_state_store.open_conversation_store` — not the
repositories underneath it. Callers are being migrated onto that surface, so a regression here is a regression
for every caller, and a test that reaches past it would keep passing while callers broke.

Each test gets a private ``HERMES_HOME``. The store resolves its own location from the path it is handed and
never re-reads the ambient environment (contract §1), so a handle opened here can only ever touch its own
``state.db`` — that isolation is what makes these tests parallel-safe.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from hermes_state_store import ConversationStore, open_conversation_store

OpenStore = Callable[..., ConversationStore]
SeedSession = Callable[..., str]


@pytest.fixture()
def store_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway profile directory; ``HERMES_HOME`` points here for the duration of the test."""
    home = tmp_path / "profile"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


@pytest.fixture()
def store_path(store_home: Path) -> Path:
    return store_home / "state.db"


@pytest.fixture()
def open_store(store_home: Path) -> Iterator[OpenStore]:
    """Factory that opens handles in this test's profile and closes whatever is still open at teardown."""
    handles: list[ConversationStore] = []

    def _open(
        *,
        read_only: bool = False,
        create: bool = True,
        path: Path | None = None,
    ) -> ConversationStore:
        handle = open_conversation_store(
            path or store_home / "state.db", read_only=read_only, create=create
        )
        handles.append(handle)
        return handle

    yield _open
    # ``close()`` is idempotent, so a test that closed its own handle is not punished for it.
    for handle in reversed(handles):
        handle.close()


@pytest.fixture()
def store(open_store: OpenStore) -> ConversationStore:
    return open_store()


@pytest.fixture()
def seed(store: ConversationStore) -> SeedSession:
    """Create a session plus one ``user`` message per content string, in order."""

    def _seed(
        session_id: str, *contents: str, source: str = "cli", **fields: Any
    ) -> str:
        store.create_session(session_id, source, **fields)
        if contents:
            store.append_messages(
                session_id, [{"role": "user", "content": text} for text in contents]
            )
        return session_id

    return _seed
