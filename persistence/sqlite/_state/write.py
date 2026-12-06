"""SessionDB write phases: local mutex patience and post-commit maintenance."""
from contextlib import contextmanager
import logging
import sqlite3
import sys
import threading
import time

logger = logging.getLogger("hermes_state")

# One holder line per database per window: under a real stall every queued writer times out at
# once, and N identical lines would bury the one that names the holder.
_OWNER_LOG_INTERVAL_S = 30.0
_owner_log_lock = threading.Lock()
_owner_logged_at: dict[str, float] = {}

# A hold past this is never transaction work at this store's scale (the heaviest observed
# transcript bodies measure ~0.1s), so the holder logs its own phase split when it finally
# lets go: patience bounds only the WAITER's acquire (writer_mutex_until), never the block
# inside BEGIN/fn/commit — without this line a minutes-long hold is invisible until a victim
# times out, and even then only its thread/site is known, not the phase or line it stuck in.
_SLOW_HOLD_LOG_S = 10.0
# At this holder age the victim log also snapshots the holder thread's stack (innermost
# first), naming the exact line the hold extends on instead of only the write's call site.
_OWNER_STACK_MIN_AGE_S = 30.0
_OWNER_STACK_FRAMES = 8


class WriterMutexTimeout(sqlite3.OperationalError):
    """The local writer is busy, not a damaged database or a provider failure.

    Carries SQLITE_BUSY so every caller that retries or defers on lock contention
    (``is_sqlite_lock_error``, ``classify_persistence_error`` -> ``"locked"``) treats it the same
    way; the type and the ``in-process`` wording tell it apart from a foreign SQLite writer, which
    surfaces as the ``another Hermes process held the state.db write lock`` error instead."""

    def __init__(self, message: str):
        super().__init__(message)
        self.sqlite_errorcode = sqlite3.SQLITE_BUSY
        self.sqlite_errorname = "SQLITE_BUSY"


_WRAPPER_NAMES = frozenset({"_write_sql", "_write_rowcount"})


def write_site(fn):
    """Where this write comes from, as code objects (no frame: locals are never retained): the
    caller of ``_execute_write`` (or of the generic ``_write_sql``/``_write_rowcount`` wrappers)
    and the write callback. Formatted only when a waiter has to name the holder."""
    caller = None
    try:
        frame = sys._getframe(2)  # 0: here, 1: _execute_write, 2: its caller
        if frame.f_code.co_name in _WRAPPER_NAMES and frame.f_back is not None:
            frame = frame.f_back
        caller = frame.f_code
    except ValueError:  # call stack shallower than expected: the callback alone names the write
        frame = None
    finally:
        frame = None
    return caller, getattr(fn, "__code__", None)


def _describe_code(code) -> str:
    module = (getattr(code, "co_filename", "") or "?").rsplit("/", 1)[-1].removesuffix(".py")
    return f"{module}:{getattr(code, 'co_qualname', None) or getattr(code, 'co_name', '?')}"


def describe_site(site) -> str:
    """``module:qualname`` of the recorded caller (and callback): code locations, never arguments."""
    if not isinstance(site, tuple):
        return "?"
    caller, callback = site
    parts = [_describe_code(code) for code in (caller, callback) if code is not None]
    return " -> ".join(parts) or "?"


@contextmanager
def writer_mutex_until(lock, deadline, *, db=None, site=None):
    """Do not let an observation or lease renewal queue forever behind another writer.

    With ``db``, the holder (thread name, write callback, acquire time) is recorded on
    ``db._writer_owner`` while held, so a refused waiter can name it. Only code locations are
    recorded: no SQL, parameters or frame locals. The context yields a phase setter: the
    holder marks ``begin``/``fn``/``commit`` as it crosses each boundary inside the hold, so
    a waiter naming a stuck holder also names the phase it is stuck in (a bare ``with``
    leaves the phase ``held``)."""
    if not lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
        if db is not None:
            _log_writer_owner(db, site)
        raise WriterMutexTimeout(
            "database is locked (in-process state.db writer mutex exceeded write patience)"
        )
    phase_cell = ["held"]
    if db is not None:
        db._writer_owner = (
            threading.current_thread().name, site, time.monotonic(), phase_cell,
            threading.get_ident(),
        )

    def set_phase(phase: str) -> None:
        phase_cell[0] = phase

    try:
        yield set_phase
    finally:
        if db is not None:
            db._writer_owner = None
        lock.release()


def _holder_stack(ident) -> str:
    """The holder thread's innermost frames (file:line func), call-stack order top-first.

    Code locations only, like the rest of the owner record: no locals, no SQL text."""
    frame = sys._current_frames().get(ident) if ident is not None else None
    if frame is None:
        return ""
    parts = []
    try:
        while frame is not None and len(parts) < _OWNER_STACK_FRAMES:
            code = frame.f_code
            module = (code.co_filename or "?").rsplit("/", 1)[-1].removesuffix(".py")
            parts.append(f"{module}:{frame.f_lineno} {code.co_name}")
            frame = frame.f_back
    finally:
        frame = None
    return " <- ".join(parts)


def _log_writer_owner(db, waiter_site) -> None:
    """One rate-limited WARNING naming who holds the writer mutex a waiter just gave up on."""
    key = str(getattr(db, "db_path", "?"))
    now = time.monotonic()
    with _owner_log_lock:
        if now - _owner_logged_at.get(key, -_OWNER_LOG_INTERVAL_S) < _OWNER_LOG_INTERVAL_S:
            return
        _owner_logged_at[key] = now
    owner = getattr(db, "_writer_owner", None)
    if owner is None:
        holder = "an untracked holder (a read served on the writer connection, a checkpoint or maintenance)"
    else:
        name, site, since = owner[:3]
        phase = owner[3][0] if len(owner) > 3 else None
        held_for = now - since
        holder = f"thread {name!r} in {describe_site(site)} (held for {held_for:.1f}s"
        if phase:
            holder += f", phase {phase}"
        holder += ")"
        if len(owner) > 4 and held_for >= _OWNER_STACK_MIN_AGE_S:
            stack = _holder_stack(owner[4])
            if stack:
                holder += f"; holder stack (innermost first): {stack}"
    logger.warning(
        "%s: in-process writer mutex unavailable within write patience for %s on thread %r; held by %s. "
        "Not a foreign SQLite writer; the refused write is retried or deferred by its caller. "
        "Logged at most once per %.0fs per database.",
        getattr(getattr(db, "db_path", None), "name", key), describe_site(waiter_site),
        threading.current_thread().name, holder, _OWNER_LOG_INTERVAL_S,
    )


def log_slow_hold(db, site, phase_s: dict) -> None:
    """Name a hold that ran past ``_SLOW_HOLD_LOG_S`` with its per-phase split, at release.

    The holder side of the owner log: victims only ever see (thread, site, age), which
    cannot distinguish a genuinely large transaction from a block inside BEGIN, the
    callback, or commit. The phase split can, and it logs even when no waiter happened
    to time out during the hold."""
    total = sum(phase_s.values())
    if total < _SLOW_HOLD_LOG_S:
        return
    split = ", ".join(f"{phase} {secs:.1f}s" for phase, secs in phase_s.items() if secs is not None)
    logger.warning(
        "%s: writer mutex held %.1fs by thread %r in %s (%s). Patience bounds only the "
        "waiter's acquire, never this hold; a block inside a phase extends it unboundedly.",
        getattr(getattr(db, "db_path", None), "name", "?"), total,
        threading.current_thread().name, describe_site(site), split,
    )


def maintain_after_commit(db):
    """Count committed writes and run due maintenance after releasing the writer mutex."""
    db._write_count += 1
    if db._write_count % db._CHECKPOINT_EVERY_N_WRITES == 0:
        db._try_wal_checkpoint()
    if db._write_count % db._FTS_MERGE_EVERY_N_WRITES == 0:
        db._try_incremental_merge_fts()
