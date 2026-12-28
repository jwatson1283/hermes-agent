"""Behavioral parity tests for ``/rename`` as an alias of ``/title``.

The registry test (tests/hermes_cli/test_commands.py) proves the alias resolves, is
advertised, and shares one handler. These tests drive the real CLI handler with a fake
session store and assert the writes, failures and pending-title state are identical to
``/title``.

The fake store mirrors the subset of GatewaySessionStore the title handler uses:
``get_compression_tip`` / ``get_session`` / ``set_session_title`` /
``get_session_by_title``.
"""

from __future__ import annotations

from tests.hermes_cli.test_cli_init import _make_cli


class _FakeStore:
    """Minimal session store that records title writes and tracks the live title."""

    def __init__(
        self,
        sessions: dict[str, dict] | None = None,
        *,
        set_result: bool = True,
    ):
        self.sessions = dict(sessions or {})
        self.title_writes: list[tuple[str, str]] = []
        self._set_result = set_result

    def get_compression_tip(self, session_id: str) -> str:
        return session_id

    def get_session(self, session_id: str) -> dict | None:
        return self.sessions.get(session_id)

    def set_session_title(self, session_id: str, title: str) -> bool:
        self.title_writes.append((session_id, title))
        if session_id not in self.sessions or not self._set_result:
            return False
        self.sessions[session_id]["title"] = title
        return True

    def get_session_by_title(self, title: str) -> dict | None:
        for session in self.sessions.values():
            if session.get("title") == title:
                return session
        return None


def _cli_for(store: _FakeStore, session_id: str = "s1", pending: str | None = None):
    """A real HermesCLI wired to the fake store; same path the REPL uses."""
    cli = _make_cli()
    cli._session_db = store
    cli.session_id = session_id
    cli._pending_title = pending
    cli._status_bar_title_checked_at = 0.0
    return cli


def _run(cli, command: str, capsys):
    result = cli.process_command(command)
    return result, capsys.readouterr().out


def _parity_run(capsys, command: str, *, sessions=None, set_result=True, pending=None):
    store = _FakeStore(sessions, set_result=set_result)
    cli = _cli_for(store, pending=pending)
    result, out = _run(cli, command, capsys)
    return result, out, store, cli


def test_rename_and_title_write_identical_titles(capsys):
    """Successful rename mutates the same row with the same value and output."""
    rename_result, rename_out, rename_store, _ = _parity_run(
        capsys, "/rename Fresh Name", sessions={"s1": {"id": "s1", "title": "Old"}}
    )
    title_result, title_out, title_store, _ = _parity_run(
        capsys, "/title Fresh Name", sessions={"s1": {"id": "s1", "title": "Old"}}
    )

    assert rename_result is True
    assert title_result is True
    assert rename_out == title_out
    assert rename_store.title_writes == title_store.title_writes
    assert rename_store.title_writes == [("s1", "Fresh Name")]
    assert rename_store.sessions["s1"]["title"] == "Fresh Name"
    assert title_store.sessions["s1"]["title"] == "Fresh Name"


def test_rename_trims_and_collapses_whitespace_like_title(capsys):
    """Leading/trailing whitespace and internal runs are normalized before writing."""
    rename_result, rename_out, rename_store, _ = _parity_run(
        capsys,
        "/rename   Spaced   Title  ",
        sessions={"s1": {"id": "s1", "title": "Old"}},
    )
    title_result, title_out, title_store, _ = _parity_run(
        capsys,
        "/title   Spaced   Title  ",
        sessions={"s1": {"id": "s1", "title": "Old"}},
    )

    assert rename_result is True and title_result is True
    assert rename_out == title_out
    assert rename_store.title_writes == title_store.title_writes
    assert rename_store.title_writes == [("s1", "Spaced Title")]
    assert rename_store.sessions["s1"]["title"] == "Spaced Title"


def test_rename_invalid_after_cleanup_matches_title(capsys):
    """A title that sanitizes to empty is rejected once, with no write."""
    outs = []
    for command in ("/rename \u200b", "/title \u200b"):
        result, out, store, _ = _parity_run(
            capsys, command, sessions={"s1": {"id": "s1", "title": "Keep"}}
        )
        assert result is True
        assert "empty after cleanup" in out.lower()
        assert store.title_writes == []
        assert store.sessions["s1"]["title"] == "Keep"
        outs.append(out)
    assert outs[0] == outs[1]


def test_rename_too_long_matches_title(capsys):
    """The length guard is shared: one error, no second contradictory
    message, no write."""
    outs = []
    for command in ("/rename " + "A" * 500, "/title " + "A" * 500):
        result, out, store, _ = _parity_run(
            capsys, command, sessions={"s1": {"id": "s1", "title": "Keep"}}
        )
        assert result is True
        assert "too long" in out.lower()
        assert "empty after cleanup" not in out.lower()
        assert store.title_writes == []
        assert store.sessions["s1"]["title"] == "Keep"
        outs.append(out)
    assert outs[0] == outs[1]


def test_rename_bare_shows_current_title_like_title(capsys):
    """Bare /rename is the same read-only listing as bare /title."""
    outs = []
    for command in ("/rename", "/title"):
        result, out, store, _ = _parity_run(
            capsys, command, sessions={"s1": {"id": "s1", "title": "Current"}}
        )
        assert result is True
        assert "Current" in out
        assert store.title_writes == []
        outs.append(out)
    assert outs[0] == outs[1]


def test_rename_queues_title_when_session_not_created(capsys):
    """A title for a not-yet-created session is queued, not written or lost."""
    store = _FakeStore({})  # session_id does not exist yet
    cli = _cli_for(store)
    result, out = _run(cli, "/rename Pending Title", capsys)
    assert result is True
    assert cli._pending_title == "Pending Title"
    assert store.title_writes == []
    assert "pending" in out.lower() or "queued" in out.lower()

    # Bare /rename reports the queued title; still no write until the session exists.
    result2, out2 = _run(cli, "/rename", capsys)
    assert result2 is True
    assert "Pending Title" in out2
    assert cli._pending_title == "Pending Title"
    assert store.title_writes == []


def test_rename_rejects_title_already_in_use(capsys):
    """When the session is missing and another session already
    has the title, refuse without a write."""
    rename_result, rename_out, rename_store, _ = _parity_run(
        capsys,
        "/rename Taken",
        sessions={"s2": {"id": "s2", "title": "Taken"}},
        pending=None,
    )
    title_result, title_out, title_store, _ = _parity_run(
        capsys,
        "/title Taken",
        sessions={"s2": {"id": "s2", "title": "Taken"}},
        pending=None,
    )
    assert rename_result is True and title_result is True
    assert rename_out == title_out
    assert "already in use" in rename_out.lower()
    assert "s2" in rename_out
    assert rename_store.title_writes == title_store.title_writes == []


def test_rename_reports_failed_write_like_title(capsys):
    """A store that declines the write produces the same not-found
    message and no success."""
    rename_result, rename_out, rename_store, _ = _parity_run(
        capsys,
        "/rename New",
        sessions={"s1": {"id": "s1", "title": "Old"}},
        set_result=False,
    )
    title_result, title_out, title_store, _ = _parity_run(
        capsys,
        "/title New",
        sessions={"s1": {"id": "s1", "title": "Old"}},
        set_result=False,
    )
    assert rename_result is True and title_result is True
    assert rename_out == title_out
    assert "session not found" in rename_out.lower()
    assert rename_store.title_writes == title_store.title_writes == [("s1", "New")]


def test_rename_is_accepted_by_the_cli_parser_and_forwards_original_text(monkeypatch):
    """Regression: /rename must reach the /title handler with
    the user's original text."""
    from hermes_cli.commands import resolve_command

    assert resolve_command("rename") is resolve_command("title")
    cli = _make_cli()
    seen: list[str] = []

    def spy_title(cmd_original: str) -> None:
        seen.append(cmd_original)

    monkeypatch.setattr(cli, "_cmd_title", spy_title)

    assert cli.process_command("/rename   My  Title  ") is True
    assert cli.process_command("/title My Title") is True
    # The parser resolves /rename to /title but preserves the original spelling/args
    # (trailing whitespace is trimmed by the CLI's command-line split).
    assert seen == ["/rename   My  Title", "/title My Title"]