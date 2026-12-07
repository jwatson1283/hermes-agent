"""Regression tests for the #151943 worker-stall supervision (F1+F2).

The reporter's run (`t_179a1dbf` run 29) produced exactly one heartbeat, then
``claim_extended reason=pid_alive`` x3 against the spawned *client* pid while the
bound interpreter (the process doing the work) sat silent for 62 minutes. The fix
judges liveness on the bound interpreter, beacons progress from inside it, and
books ``stalled`` with context once the beacon lapses past the progress window.

These tests use real sleeper child processes as the client/bound pids so the
fingerprint-checked ``_worker_alive`` and the real SIGTERM termination paths run
unmocked; only the clock (row timestamps) is rewound. Cross-platform: no pipes,
no provider.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

PROGRESS_WINDOW = 600


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_PROGRESS_STALE_SECONDS", str(PROGRESS_WINDOW))
    conn = kbc.connect(tmp_path / "kanban.db")
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def sleeper():
    """Spawn real child processes to stand in for worker client / bound pid."""
    procs: list[subprocess.Popen] = []

    def spawn() -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        procs.append(proc)
        return proc

    yield spawn
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


def _events(conn, tid: str, kind: str) -> list[dict]:
    return [
        json.loads(row[0] or "{}")
        for row in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind=? ORDER BY id",
            (tid, kind),
        )
    ]


def _seed_running(
    conn,
    *,
    client_pid: int,
    bound_pid: int | None = None,
    bound_started_at=None,
    beacon: bool = False,
    hb_age: int = 100,
    run_age: int = 7200,
    max_retries: int = 5,
) -> tuple[str, int, str]:
    """Claim a task and rewind its clock: expired claim, heartbeat ``hb_age`` old.

    ``bound_pid``/``bound_started_at`` model the ``worker_bound`` event the bound
    interpreter writes at admission; ``beacon`` writes one progress-beacon
    heartbeat before the timestamps are rewound.
    """
    tid = kb.create_task(conn, title="stall", assignee="w", max_retries=max_retries)
    claimed = kb.claim_task(conn, tid)
    run_id = kb.get_task(conn, tid).current_run_id
    kbd._set_worker_pid(conn, tid, client_pid)
    if bound_pid is not None:
        kb._append_event(
            conn, tid, "worker_bound",
            {"pid": bound_pid, "started_at": bound_started_at,
             "claim_lock": claimed.claim_lock},
            run_id=run_id,
        )
    if beacon:
        assert kbd.heartbeat_worker(
            conn, tid, note=kb.PROGRESS_BEACON_NOTE, expected_run_id=run_id)
    now = int(time.time())
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET last_heartbeat_at=?, claim_expires=?, started_at=? WHERE id=?",
            (now - hb_age, now - 10, now - run_age, tid),
        )
        conn.execute(
            "UPDATE task_runs SET started_at=? WHERE id=?", (now - run_age, run_id))
    return tid, run_id, claimed.claim_lock


def _expire_claim(conn, tid: str, *, hb_age: int) -> None:
    now = int(time.time())
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET last_heartbeat_at=?, claim_expires=? WHERE id=?",
            (now - hb_age, now - 10, tid),
        )


def _run_row(conn, run_id: int):
    return conn.execute(
        "SELECT outcome, status, error FROM task_runs WHERE id=?", (run_id,)).fetchone()


class TestLegacyPidAliveExtensionPath:
    """Pre-beacon runs keep the old behaviour — the reporter's exact sequence."""

    def test_extends_repeatedly_then_reclaims_at_heartbeat_boundary(self, board, sleeper):
        conn = board
        client = sleeper()
        # No worker_bound event: a pre-beacon binary. Fresh heartbeat (< 3600 s)
        # + live client pid -> claim_extended(pid_alive), as in the report.
        tid, run_id, _ = _seed_running(conn, client_pid=client.pid, hb_age=100)

        for _ in range(3):
            assert kb.release_stale_claims(conn) == 0
            assert kb.get_task(conn, tid).status == "running"
            _expire_claim(conn, tid, hb_age=100)

        extended = _events(conn, tid, "claim_extended")
        assert [e["reason"] for e in extended] == ["pid_alive"] * 3

        # Heartbeat crosses the 3600 s backstop: reclaim, outcome=reclaimed
        # (NOT stalled — no beacon was ever seen, so no stall verdict).
        _expire_claim(conn, tid, hb_age=3700)
        assert kb.release_stale_claims(conn) == 1

        run = _run_row(conn, run_id)
        assert run["outcome"] == "reclaimed"
        reclaimed = _events(conn, tid, "reclaimed")
        assert len(reclaimed) == 1
        assert reclaimed[0].get("stall_reason") is None
        assert reclaimed[0]["progress_beacon_seen"] is False
        # The live client was really terminated by the sweep.
        client.wait(timeout=10)
        assert client.returncode is not None


class TestBoundPidStallBooking:
    def test_fresh_beacon_extends_claim_with_bound_evidence(self, board, sleeper):
        conn = board
        client, bound = sleeper(), sleeper()
        tid, _run_id, _ = _seed_running(
            conn, client_pid=client.pid, bound_pid=bound.pid,
            bound_started_at=kbd._process_fingerprint(bound.pid),
            beacon=True, hb_age=100)

        assert kb.release_stale_claims(conn) == 0
        assert kb.get_task(conn, tid).status == "running"
        extended = _events(conn, tid, "claim_extended")
        assert extended[-1]["bound_pid"] == bound.pid
        assert extended[-1]["bound_alive"] is True
        assert extended[-1]["progress_beacon_seen"] is True
        assert bound.poll() is None and client.poll() is None

    def test_lapsed_beacon_books_stalled_with_context(self, board, sleeper):
        conn = board
        client, bound = sleeper(), sleeper()
        tid, run_id, _ = _seed_running(
            conn, client_pid=client.pid, bound_pid=bound.pid,
            bound_started_at=kbd._process_fingerprint(bound.pid),
            beacon=True, hb_age=PROGRESS_WINDOW + 100)

        # The worker log the dispatcher captured up to the wedge is evidence.
        log_path = kb.worker_log_path(tid)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_bytes(b"Session: wedged\n")

        assert kb.release_stale_claims(conn) == 1

        run = _run_row(conn, run_id)
        assert run["outcome"] == "stalled"
        assert "progress_beacon_lapsed" in run["error"]

        payload = _events(conn, tid, "reclaimed")[-1]
        assert payload["stall_reason"] == "progress_beacon_lapsed"
        assert payload["progress_stale"] is True
        assert payload["progress_window_seconds"] == PROGRESS_WINDOW
        assert payload["bound_pid"] == bound.pid
        assert payload["bound_alive"] is True
        assert payload["client_alive"] is True
        assert payload["worker_log"]["exists"] is True
        assert payload["worker_log"]["size_bytes"] == len(b"Session: wedged\n")

        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert task.consecutive_failures == 1
        assert "progress_beacon_lapsed" in (task.last_failure_error or "")

    def test_bound_interpreter_gone_under_live_client_books_stalled(self, board, sleeper):
        conn = board
        client, bound = sleeper(), sleeper()
        # Bound pid exists but under a foreign fingerprint (recycled / wrong
        # process): not our interpreter, even though the client is healthy.
        tid, run_id, _ = _seed_running(
            conn, client_pid=client.pid, bound_pid=bound.pid,
            bound_started_at="0|1", beacon=True, hb_age=100)

        assert kb.release_stale_claims(conn) == 1
        assert _run_row(conn, run_id)["outcome"] == "stalled"
        payload = _events(conn, tid, "reclaimed")[-1]
        assert payload["stall_reason"] == "bound_interpreter_gone"
        assert payload["bound_alive"] is False
        assert payload["client_alive"] is True
        assert payload["progress_stale"] is False


class TestDetectStaleRunning:
    def test_beacon_lapse_bypasses_the_long_stale_gate(self, board, sleeper):
        conn = board
        bound = sleeper()
        # Client is our own test pid under a foreign fingerprint: judged dead,
        # never signalled (the recycled-pid guard), while the bound child is
        # the live interpreter that must be terminated.
        tid, run_id, _ = _seed_running(
            conn, client_pid=os.getpid(), bound_pid=bound.pid,
            bound_started_at=kbd._process_fingerprint(bound.pid),
            beacon=True, hb_age=PROGRESS_WINDOW + 100, run_age=7200)
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET worker_started_at='0|1' WHERE id=?", (tid,))

        # Run age (7200 s) is far below the 4 h gate, yet the lapsed beacon
        # books `stalled` now — minutes, not hours.
        assert kbd.detect_stale_running(conn, stale_timeout_seconds=14400) == [tid]
        assert _run_row(conn, run_id)["outcome"] == "stalled"

        payload = _events(conn, tid, "stalled")[-1]
        assert payload["progress_stale"] is True
        assert payload["bound_pid"] == bound.pid
        assert payload["bound_alive"] is True
        assert payload["bound_termination"]["terminated"] is True
        bound.wait(timeout=10)
        assert bound.returncode is not None

    def test_fresh_beacon_is_left_running(self, board, sleeper):
        conn = board
        bound = sleeper()
        tid, _run_id, _ = _seed_running(
            conn, client_pid=os.getpid(), bound_pid=bound.pid,
            bound_started_at=kbd._process_fingerprint(bound.pid),
            beacon=True, hb_age=100, run_age=7200)
        assert kbd.detect_stale_running(conn, stale_timeout_seconds=14400) == []
        assert kb.get_task(conn, tid).status == "running"
        assert bound.poll() is None


class TestProgressBeacon:
    def test_beacon_writes_heartbeat_and_marks_seen(self, board, sleeper):
        conn = board
        client = sleeper()
        tid, run_id, claim_lock = _seed_running(conn, client_pid=client.pid, hb_age=100)

        assert kb._progress_beacon_seen(conn, tid, run_id) is False
        assert kbd.progress_beacon(conn, tid, run_id=run_id, claim_lock=claim_lock) is True
        assert kb._progress_beacon_seen(conn, tid, run_id) is True
        notes = [e.get("note") for e in _events(conn, tid, "heartbeat")]
        assert notes[-1] == kb.PROGRESS_BEACON_NOTE

    def test_beacon_rejects_wrong_run(self, board, sleeper):
        conn = board
        client = sleeper()
        tid, run_id, claim_lock = _seed_running(conn, client_pid=client.pid, hb_age=100)

        assert kbd.progress_beacon(
            conn, tid, run_id=run_id + 999, claim_lock=claim_lock) is False
        assert kb._progress_beacon_seen(conn, tid, run_id) is False
        assert _events(conn, tid, "heartbeat") == []

    def test_beacon_thread_keeps_beaconing_while_turn_thread_blocks(
            self, board, sleeper, monkeypatch, tmp_path):
        """The beacon is a timer thread inside the bound interpreter: it must
        fires even when the turn thread makes no activity progress at all."""
        from gateway import session_kanban

        conn = board
        client = sleeper()
        tid, run_id, claim_lock = _seed_running(conn, client_pid=client.pid, hb_age=100)
        # The thread starts on a live claim (as in production); heartbeat_claim
        # fails closed on an expired one and the thread exits.
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET claim_expires=? WHERE id=?",
                (int(time.time()) + 900, tid))
        monkeypatch.setattr(
            session_kanban, "_PROGRESS_BEACON_INTERVAL_SECONDS", 0.05)
        session_kanban._TURNS_DONE.clear()
        try:
            session_kanban._start_progress_beacon(
                tmp_path / "kanban.db", tid, run_id, claim_lock)
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                seen = [
                    e for e in _events(conn, tid, "heartbeat")
                    if e.get("note") == kb.PROGRESS_BEACON_NOTE
                ]
                if len(seen) >= 2:
                    break
                time.sleep(0.05)
            assert len(seen) >= 2, "beacon thread never fired while main thread blocked"
        finally:
            session_kanban._TURNS_DONE.set()
            time.sleep(0.2)
            session_kanban._TURNS_DONE.clear()


def test_worker_alive_false_for_dead_spawned_pid(board, sleeper):
    """Guard pin (#151943): a dead pid is never alive, whatever the fingerprint.
    (The recycled-pid semantics are pinned in test_kanban_worker_pid_fingerprint.)"""
    proc = sleeper()
    fingerprint = kbd._process_fingerprint(proc.pid)
    assert kbd._worker_alive(proc.pid, fingerprint) is True
    proc.kill()
    proc.wait(timeout=10)
    assert kbd._worker_alive(proc.pid, fingerprint) is False
    assert kbd._worker_alive(proc.pid, None) is False
