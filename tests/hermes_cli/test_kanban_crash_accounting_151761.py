"""Regression tests for the #151761 dispatch crash accounting fix.

The report: dispatch refused to spawn a worker and auto-blocked the card
after two crashes. Root cause was accounting, not the threshold —
``DEFAULT_FAILURE_LIMIT = 2`` is intended and pinned (see
``test_kanban_managed_worker_loss.py``). The five defects, each pinned here
against the REAL dispatcher (``dispatch_once`` / ``detect_crashed_workers``):

  happy path   a fresh card spawns its worker on the first attempt;
  A            two plain (settled/no-receipt) crashes block at exactly the
               default limit — the intended threshold, unchanged;
  E            the configured ``kanban.failure_limit`` governs the crash
               breaker (no trip at the default 2, no oscillation against
               ``recompute_ready``);
  B            a systemic same-error wave (>= 3 cards in one tick) logs a
               host warning instead of sticky-blocking every card at 1;
  C            a ``worker_lost`` whose admission settled ``unknown`` books
               through the infrastructure exemption (free), while a SETTLED
               admission still charges (pinned A3 semantics);
  D            an ``unknown`` admission on a never-bound run with a lapsed
               claim reclaims free instead of stranding the card ``running``;
  1            the worker client exits ``KANBAN_OWNER_REFUSED_EXIT_CODE``
               (76) on an owner-retained ``unknown`` receipt, and the
               dispatcher requeues it free — never a swallowed exit 1 crash.

Plus the counter lifecycle the threshold relies on: spawning does NOT clear
``consecutive_failures`` (a spawn proves the worker started, not that the
run succeeded), completion does, and an operator unblock after an
auto-block resets the budget.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import psutil
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_owner_recovery as kor
from hermes_cli import kanban_worker_client as kwc
from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_admission, seed_session

HOST = kb._claimer_id().split(":", 1)[0]
FINGERPRINT = "00000000-0000-4000-8000-000000000000:1|1000"
CLAIM_LAPSED = -1800


def _absent_pid(base: int = 3_700_000) -> int:
    pid = base
    while psutil.pid_exists(pid):
        pid += 1
    return pid


@pytest.fixture
def board(tmp_path, monkeypatch):
    """An isolated HERMES_HOME board plus the owner ledger receipts point at."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    if hasattr(kbd, "_recent_worker_exits"):
        kbd._recent_worker_exits.clear()
    kb.init_db()
    conn = kbc.connect()
    ledger = tmp_path / "state.db"
    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        seed_session(store, "sess-1", "cli")
        seed_session(store, "sess-2", "cli")
        yield _Board(conn, ledger, store)
    conn.close()


class _Board:
    def __init__(self, conn, ledger: Path, store):
        self.conn = conn
        self.ledger = ledger
        self.store = store

    def dead_run(self, tid: str, *, existed: bool = False, admission=None,
                 worker_bound: bool = True, worker_lost="managed_worker_failed",
                 claim_expires_in: int = 900, heartbeat_age=30,
                 session: str = "sess-1", dead_seconds: int = 120) -> int:
        """Seed one ``running`` attempt whose managed worker then died.

        ``admission`` is the owner-ledger row for this run's receipt:
        ``None`` (no receipt at all), ``("unknown", None)`` (owner retained
        the attempt after losing its worker) or ``("terminal",
        "interrupted")`` (settled). With ``existed=True`` a new run row is
        attached to the existing task (the next attempt), preserving its
        failure counter.
        """
        now = int(time.time())
        pid = _absent_pid()
        lock = f"{HOST}:{_absent_pid(base=3_900_000)}"
        started = now - dead_seconds
        run_id = int(self.conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, claim_lock, claim_expires,"
            " worker_pid, started_at) VALUES (?, 'professor', 'running', ?, ?, ?, ?)",
            (tid, lock, now + claim_expires_in, pid, started),
        ).lastrowid)
        if existed:
            self.conn.execute(
                "UPDATE tasks SET status='running', claim_lock=?, claim_expires=?,"
                " worker_pid=?, worker_started_at=?, last_heartbeat_at=?,"
                " current_run_id=?, started_at=? WHERE id=?",
                (lock, now + claim_expires_in, pid, FINGERPRINT,
                 (now - heartbeat_age) if heartbeat_age is not None else None,
                 run_id, started, tid),
            )
        else:
            self.conn.execute(
                "INSERT OR REPLACE INTO tasks (id, title, assignee, status, created_at,"
                " claim_lock, claim_expires, worker_pid, worker_started_at,"
                " last_heartbeat_at, current_run_id, started_at, priority)"
                " VALUES (?, ?, 'professor', 'running', ?, ?, ?, ?, ?, ?, ?, ?, 5)",
                (tid, tid, now - 86400, lock, now + claim_expires_in, pid, FINGERPRINT,
                 (now - heartbeat_age) if heartbeat_age is not None else None,
                 run_id, started),
            )

        def ev(kind, payload, ts):
            self.conn.execute(
                "INSERT INTO task_events (task_id, run_id, kind, payload, created_at)"
                " VALUES (?,?,?,?,?)", (tid, run_id, kind, json.dumps(payload), ts))

        ev("claimed", {"lock": lock}, started)
        ev("spawned", {"pid": pid, "started_at": FINGERPRINT}, started)
        if worker_bound:
            ev("worker_bound", {"pid": _absent_pid(base=3_800_000),
                                "started_at": FINGERPRINT, "claim_lock": lock}, started + 5)
        if admission is not None:
            request_id = f'kanban:["default","{tid}",{run_id}]'
            seed_admission(self.store, session, request_id, *admission)
            ev("owner_admitted", {"db": str(self.ledger), "session_id": session,
                                  "request_id": request_id, "pid": _absent_pid(base=3_950_000)}, started + 3)
        if worker_lost:
            ev("worker_lost", {"reason": worker_lost, "claim_lock": lock, "run_id": run_id,
                               "pid": pid, "bound": bool(worker_bound)}, started + 24)
        self.conn.commit()
        return run_id

    def state(self, tid: str) -> dict:
        return dict(self.conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone())

    def run(self, run_id: int) -> dict:
        return dict(self.conn.execute(
            "SELECT * FROM task_runs WHERE id = ?", (run_id,)).fetchone())

    def events(self, tid: str, kind: str) -> list:
        return [r[0] for r in self.conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id",
            (tid, kind))]

    def tick(self, *, failure_limit: int | None = None, **kwargs) -> kbd.DispatchResult:
        """One real dispatcher tick in its reclaim phase (no spawn slot)."""
        return kbd.dispatch_once(self.conn, max_spawn=0, failure_limit=failure_limit,
                                 stale_timeout_seconds=0, **kwargs)


# --- happy path: a fresh card spawns on its first attempt --------------------

def test_a_fresh_card_spawns_its_worker_on_the_first_attempt(board, all_assignees_spawnable):
    spawns = []

    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 424242

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="first attempt", assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=fake_spawn, failure_limit=2)
        row = board.state(tid)

    assert [s[0] for s in res.spawned] == [tid]
    assert spawns == [tid]
    assert row["status"] == "running"
    assert row["current_run_id"] is not None
    assert row["consecutive_failures"] == 0
    assert res.auto_blocked == []


# --- A: two plain crashes block at exactly the intended default threshold ----

def test_two_plain_crashes_block_at_exactly_the_default_limit(board):
    """The threshold itself is pinned behaviour (#151761 was the accounting)."""
    assert kbd.DEFAULT_FAILURE_LIMIT == 2
    board.dead_run("t_twice", admission=None)
    r1 = board.tick(failure_limit=2)
    s1 = board.state("t_twice")
    assert (s1["status"], s1["consecutive_failures"]) == ("ready", 1)
    assert r1.auto_blocked == [] and r1.crashed == ["t_twice"]

    board.dead_run("t_twice", existed=True, admission=None)
    r2 = board.tick(failure_limit=2)
    s2 = board.state("t_twice")
    assert (s2["status"], s2["consecutive_failures"]) == ("blocked", 2)
    assert r2.auto_blocked == ["t_twice"]
    assert board.events("t_twice", "gave_up"), "expected a gave_up event at the limit"


# --- E: the configured failure_limit governs the crash breaker ---------------

def test_configured_failure_limit_governs_the_crash_breaker(board):
    """At failure_limit=5 two losses are ready/2 — no trip at the default 2,
    and a later tick does not oscillate the card back (recompute_ready)."""
    board.dead_run("t_cfg", admission=None)
    board.tick(failure_limit=5)
    board.dead_run("t_cfg", existed=True, admission=None)
    res = board.tick(failure_limit=5)
    s = board.state("t_cfg")
    assert (s["status"], s["consecutive_failures"]) == ("ready", 2)
    assert res.auto_blocked == []
    assert board.events("t_cfg", "gave_up") == []
    # No oscillation: another tick at the same limit leaves it ready.
    board.tick(failure_limit=5)
    assert board.state("t_cfg")["status"] == "ready"


def test_failure_limit_one_blocks_on_the_first_plain_crash(board):
    board.dead_run("t_limit1", admission=None)
    board.tick(failure_limit=1)
    s = board.state("t_limit1")
    assert (s["status"], s["consecutive_failures"]) == ("blocked", 1)


# --- B: a systemic wave is a host signal, not per-card sticky blocks ---------

def test_systemic_wave_does_not_sticky_block_each_card_at_one_failure(board, caplog):
    tids = ["t_host_a", "t_host_b", "t_host_c"]
    for tid in tids:
        board.dead_run(tid, admission=None)
    with caplog.at_level(logging.WARNING, logger="hermes_cli.kanban_db"):
        res = board.tick(failure_limit=2)
    for tid in tids:
        s = board.state(tid)
        assert (s["status"], s["consecutive_failures"]) == ("ready", 1), tid
        assert board.events(tid, "gave_up") == [], tid
    assert res.auto_blocked == []
    assert "systemic" in caplog.text


# --- C: unknown-admission losses are free; settled admissions still charge ---

def test_unknown_admission_worker_loss_books_through_the_infrastructure_exemption(board):
    run_id = board.dead_run("t_unknown", admission=("unknown", None), worker_bound=True)
    board.tick(failure_limit=2)
    s = board.state("t_unknown")
    run = board.run(run_id)
    assert (s["status"], s["consecutive_failures"]) == ("ready", 0)
    assert run["outcome"] == "crashed"
    assert json.loads(run["metadata"])["infrastructure"] is True
    # And it never accumulates: a second identical loss is still free. (A
    # different session: the ledger refuses a second ``unknown`` admission
    # on a session that already has one.)
    board.dead_run("t_unknown", existed=True, admission=("unknown", None),
                   worker_bound=True, session="sess-2")
    board.tick(failure_limit=2)
    assert board.state("t_unknown")["consecutive_failures"] == 0
    assert board.events("t_unknown", "gave_up") == []


def test_settled_admission_worker_loss_still_charges_the_breaker(board):
    """Pinned A3 semantics: a settled terminal admission asserts the turn
    ended, so the loss books as a plain crash against the budget."""
    run_id = board.dead_run("t_settled", admission=("terminal", "interrupted"),
                            worker_bound=True)
    board.tick(failure_limit=2)
    s = board.state("t_settled")
    run = board.run(run_id)
    assert (s["status"], s["consecutive_failures"]) == ("ready", 1)
    assert run["outcome"] == "crashed"
    assert json.loads(run["metadata"] or "{}").get("infrastructure") is not True


# --- D: unknown + never-bound must not strand the card running ---------------

def test_unknown_never_bound_attempt_reclaims_free_instead_of_stranding(board):
    board.dead_run("t_unbound_unknown", admission=("unknown", None), worker_bound=False,
                   claim_expires_in=CLAIM_LAPSED, heartbeat_age=7200, session="sess-2")
    assert kor.owner_attempt_provably_over(board.conn, "t_unbound_unknown") is True
    assert kor.owner_attempt_never_ran(board.conn, "t_unbound_unknown") is True
    board.tick(failure_limit=2)
    board.tick(failure_limit=2)
    s = board.state("t_unbound_unknown")
    assert (s["status"], s["consecutive_failures"]) == ("ready", 0)


# --- 1: owner-refused exit 76 — requeued free, never a crash -----------------

def test_worker_client_exits_owner_refused_code_on_unknown_receipt():
    code = kwc._exit_code({"status": "unknown"}, {}, "")
    assert code == kb.KANBAN_OWNER_REFUSED_EXIT_CODE == 76
    assert kbd._exit_code_kind(code) == ("owner_refused", 76)
    # The pre-fix behaviour (swallowed exit 1) would classify as nonzero_exit.
    assert kbd._exit_code_kind(1) == ("nonzero_exit", 1)


def test_owner_refused_trailer_requeues_free_twice_and_the_guard_spaces_it(board, monkeypatch):
    """End to end through the crash sweep's trailer classification: two
    owner-refused losses leave the card ready/0, and the respawn guard
    spaces the retry instead of the breaker blocking it."""
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    tid = kb.create_task(board.conn, title="owner refused", assignee="a")
    for i in range(2):
        board.conn.commit()
        claimed = kb.claim_task(board.conn, tid, claimer=f"{HOST}:w{71000 + i}")
        assert claimed is not None
        board.conn.execute(
            "UPDATE tasks SET worker_pid=?, worker_started_at=NULL, started_at=? WHERE id=?",
            (71000 + i, int(time.time()) - 120, tid))
        board.conn.commit()
        log = kb.worker_log_path(tid)
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write("Kanban owner refused: Kanban execution unknown; retained by owner\n"
                     f"{KANBAN_WORKER_EXIT_TRAILER}{kb.KANBAN_OWNER_REFUSED_EXIT_CODE}\n")
        crashed = kbd.detect_crashed_workers(board.conn)
        owner_refused = list(getattr(kbd.detect_crashed_workers, "_last_owner_refused", []))
        task = kb.get_task(board.conn, tid)
        run = board.conn.execute(
            "SELECT outcome FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (tid,)).fetchone()
        assert tid in owner_refused and tid not in crashed
        assert task.status == "ready" and task.consecutive_failures == 0
        assert run["outcome"] == "owner_refused"

    from hermes_cli.kanban_db_respawn_guard import check_respawn_guard
    assert check_respawn_guard(board.conn, tid) == "infrastructure_cooldown"


def test_dispatch_result_surfaces_owner_refused_in_suppression_summary():
    res = kbd.DispatchResult(owner_refused=["t_x", "t_y"])
    assert "owner_refused=2" in kbd.describe_suppression([res])


# --- counter lifecycle: spawn does not clear, completion/unblock do ----------

def test_spawn_success_does_not_clear_the_crash_counter_but_completion_does(board, all_assignees_spawnable):
    board.dead_run("t_counter", admission=None)
    board.tick(failure_limit=2)
    assert board.state("t_counter")["consecutive_failures"] == 1

    def fake_spawn(task, workspace, board=None):
        return 424243

    res = kbd.dispatch_once(board.conn, spawn_fn=fake_spawn, failure_limit=2)
    assert [s[0] for s in res.spawned] == ["t_counter"]
    # A spawn proves the worker could start, not that the run will succeed:
    # the counter (and its error stamp) survive the respawn.
    assert board.state("t_counter")["consecutive_failures"] == 1

    # Completion is the success that clears the counter. Back the card to
    # the documented manual-completion path (ready, no live claim fence).
    board.conn.execute(
        "UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL,"
        " claim_expires=NULL, worker_pid=NULL, worker_started_at=NULL WHERE id='t_counter'")
    board.conn.commit()
    assert kb.complete_task(board.conn, "t_counter", result="ok", summary="done")
    s = board.state("t_counter")
    assert s["status"] == "done"
    assert s["consecutive_failures"] == 0
    assert s["last_failure_error"] is None


def test_unblock_after_auto_block_resets_the_counter(board):
    board.dead_run("t_unblock", admission=None)
    board.tick(failure_limit=2)
    board.dead_run("t_unblock", existed=True, admission=None)
    board.tick(failure_limit=2)
    s = board.state("t_unblock")
    assert (s["status"], s["consecutive_failures"]) == ("blocked", 2)

    assert kb.unblock_task(board.conn, "t_unblock") is True
    s = board.state("t_unblock")
    assert s["status"] == "ready"
    assert s["consecutive_failures"] == 0
    assert s["last_failure_error"] is None

    # A fresh budget: the next single loss is ready/1, not an instant re-block.
    board.dead_run("t_unblock", existed=True, admission=None)
    board.tick(failure_limit=2)
    s = board.state("t_unblock")
    assert (s["status"], s["consecutive_failures"]) == ("ready", 1)
