"""A writer-mutex hold is bounded only on the WAITER side: patience caps the acquire wait
(``writer_mutex_until``), never the block inside BEGIN/fn/commit. The 2026-12-05 incident
(``_execute_transcript_write`` holding the mutex 213.4s, starving lease refreshes and the
completion ledger) was invisible at the holder: victims named only thread/site/age.

These tests pin the holder-side attribution added for that incident:

* a hold past ``_SLOW_HOLD_LOG_S`` logs its per-phase split (begin/fn/commit) at release;
* a timed-out waiter's owner line names the holder's current phase;
* past ``_OWNER_STACK_MIN_AGE_S`` the owner line also snapshots the holder thread's stack,
  naming the exact line the hold extends on;
* fast writes log nothing and the owner record is still cleared on release.
"""

import logging
import threading
import time
from types import SimpleNamespace

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state import write as write_mod
from persistence.sqlite._state.write import WriterMutexTimeout, _log_writer_owner, write_site
from persistence.sqlite.conversation._store.sessions import create_session
from tests.waiting import wait_until


@pytest.fixture()
def db(tmp_path):
    handle = StoreHolder(tmp_path / "state.db")
    create_session(handle, "owned", "test")
    yield handle
    handle.close()


def _blocking_write(db, entered, release):
    """Hold the writer mutex inside fn (phase ``fn``) until *release* is set."""

    def slow_write(conn):
        entered.set()
        release.wait(10)
        conn.execute("UPDATE sessions SET title = ? WHERE id = ?", ("kept", "owned"))
        return "done"

    holder = threading.Thread(target=lambda: db._execute_write(slow_write), name="slow-transcript-writer")
    holder.start()
    assert entered.wait(5), "holder never took the writer mutex"
    return holder


def test_slow_hold_logs_phase_split_at_release(db, caplog, monkeypatch):
    monkeypatch.setattr(write_mod, "_SLOW_HOLD_LOG_S", 0.1)
    entered, release = threading.Event(), threading.Event()
    holder = _blocking_write(db, entered, release)
    time.sleep(0.3)  # well past the patched threshold, spent inside fn
    release.set()
    holder.join(5)
    assert not holder.is_alive()

    lines = [r.getMessage() for r in caplog.records if "writer mutex held" in r.getMessage()]
    assert len(lines) == 1
    (line,) = lines
    assert "slow-transcript-writer" in line
    assert "fn 0." in line or "fn 1." in line  # the split attributes the hold to fn, not begin/commit
    assert "begin 0." in line
    assert getattr(db, "_writer_owner", None) is None


def test_fast_write_logs_no_slow_hold(db, caplog, monkeypatch):
    monkeypatch.setattr(write_mod, "_SLOW_HOLD_LOG_S", 0.1)
    with caplog.at_level(logging.WARNING, logger="hermes_state"):
        db._execute_write(lambda conn: conn.execute("UPDATE sessions SET title = title WHERE id = 'owned'"))
    assert "writer mutex held" not in caplog.text


def test_waiter_owner_line_names_holder_phase(db, caplog):
    entered, release = threading.Event(), threading.Event()
    holder = _blocking_write(db, entered, release)
    try:
        with caplog.at_level(logging.WARNING, logger="hermes_state"):
            with pytest.raises(WriterMutexTimeout):
                db._execute_write(lambda conn: None, patience_s=0.05)
    finally:
        release.set()
        holder.join(5)
    assert "phase fn" in caplog.text
    assert "slow-transcript-writer" in caplog.text


def test_owner_line_includes_holder_stack_past_min_age(caplog, monkeypatch):
    monkeypatch.setattr(write_mod, "_OWNER_STACK_MIN_AGE_S", 0.05)
    time.sleep(0.1)  # let the crafted owner age past the patched threshold

    def probe(conn):  # code object only; never called
        pass

    fake_db = SimpleNamespace(
        db_path="/tmp/stack-probe-state.db",
        _writer_owner=(
            "probe-thread", write_site(probe), time.monotonic() - 0.2, ["commit"],
            threading.get_ident(),
        ),
    )
    with caplog.at_level(logging.WARNING, logger="hermes_state"):
        _log_writer_owner(fake_db, write_site(probe))
    assert "phase commit" in caplog.text
    assert "holder stack" in caplog.text
    assert "_log_writer_owner" in caplog.text or "test_owner_line_includes_holder_stack" in caplog.text


def test_owner_line_omits_stack_below_min_age(caplog):
    def probe(conn):  # code object only; never called
        pass

    fake_db = SimpleNamespace(
        db_path="/tmp/stack-probe-young-state.db",
        _writer_owner=(
            "probe-thread", write_site(probe), time.monotonic(), ["fn"],
            threading.get_ident(),
        ),
    )
    with caplog.at_level(logging.WARNING, logger="hermes_state"):
        _log_writer_owner(fake_db, write_site(probe))
    assert "phase fn" in caplog.text
    assert "holder stack" not in caplog.text


def test_slow_commit_still_lands_and_clears_owner(db):
    entered = threading.Event()

    def slowish(conn):
        entered.set()
        time.sleep(0.05)
        return conn.execute("UPDATE sessions SET title = ? WHERE id = ?", ("landed", "owned")).rowcount

    assert db._execute_write(slowish) == 1
    assert wait_until(lambda: getattr(db, "_writer_owner", None) is None, timeout=5)
