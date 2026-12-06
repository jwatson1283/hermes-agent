#!/usr/bin/env python3
"""Test double for the load-lock CLI.

The load-lock Hermes plugin is a thin Python half that shells out to
``load-lock`` and interprets its JSON/exit-code protocol (see
``plugins/hermes/runtime.py: call_cli``). These tests cannot assume Node >= 20
or a per-user daemon on the machine running them, so this script speaks that
protocol instead: one JSON object on stdout, outcome in the exit code —

  0   granted / done
  68  queued, still queued, still running (a valid, non-error answer)
  69  offer/wait resolution: denied, reclaimed, no longer startable
  70  internal error

It is deliberately not a daemon: state lives in ``$LOAD_LOCK_STUB_STATE``
(passed through the plugin's ``LOAD_LOCK_*`` env allowlist) and covers only
what the Hermes-facing tests need. The real semaphore — FIFO ordering, offers,
lease expiry, process-group watching — is covered upstream by the plugin's own
``node --test`` suites and is not re-implemented here.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

CAPACITY = 1


def state_dir() -> Path:
    path = Path(os.environ.get("LOAD_LOCK_STUB_STATE") or ".")
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_state() -> dict:
    try:
        return json.loads((state_dir() / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    (state_dir() / "state.json").write_text(json.dumps(state))


def flag(argv, name, default=None):
    """Return the value after ``name``; ``True`` for a bare switch."""
    if name not in argv:
        return default
    index = argv.index(name)
    if index + 1 < len(argv) and not argv[index + 1].startswith("--"):
        return argv[index + 1]
    return True


def emit(payload: dict) -> None:
    print(json.dumps(payload))


def log_call(argv) -> None:
    with (state_dir() / "calls.jsonl").open("a") as handle:
        handle.write(json.dumps(list(argv)) + "\n")


def acquire(argv, state) -> int:
    op_key = flag(argv, "--op-key")
    reason = flag(argv, "--reason")
    agent = flag(argv, "--agent")
    pool = flag(argv, "--pool") or "default"
    granted = state.setdefault("granted", {})
    # Idempotency is the CLI's job: the same op_key answers with the same
    # request, token included, and never consumes a second slot.
    if op_key in granted:
        entry = dict(granted[op_key], idempotent=True)
        emit({"state": "granted", "position": 0, "entry": entry})
        return 0
    if state.get("used", 0) >= CAPACITY:
        if flag(argv, "--no-queue", False):
            emit(
                {
                    "state": "denied",
                    "error": f"pool '{pool}' is at capacity ({CAPACITY}/{CAPACITY}) and no-queue was requested",
                }
            )
            return 69
        entry = {
            "request_id": f"req_{len(granted) + 1}",
            "agent": agent,
            "reason": reason,
        }
        emit(
            {
                "state": "queued",
                "position": 1,
                "entry": entry,
                "next_action": "You are queued; call wait_for_turn to sleep until the permit is offered.",
            }
        )
        return 68
    serial = len(granted) + 1
    entry = {
        "request_id": f"req_{serial}",
        "permit_token": f"permit_{serial}",
        "reason": reason,
        "agent": agent,
        "pool": pool,
        "position": 0,
        "phase": "granted",
        "start_deadline": "2026-12-04T23:59:59Z",
    }
    granted[op_key] = entry
    state["used"] = state.get("used", 0) + 1
    save_state(state)
    emit({"state": "granted", "position": 0, "entry": entry})
    return 0


def release(argv, state) -> int:
    token = flag(argv, "--permit")
    released = state.setdefault("released", [])
    first = token not in released
    if first:
        released.append(token)
        state["used"] = max(state.get("used", 1) - 1, 0)
        save_state(state)
    # Releasing twice is not an error: the permit is gone either way.
    emit({"released": first, "entry": {"permit_token": token, "phase": "released"}})
    return 0


def run(argv) -> int:
    command = " ".join(argv[argv.index("--") + 1 :]) if "--" in argv else ""
    # runtime.run_cli appends its own --json last, after the command.
    command = command.removesuffix(" --json")
    permit = flag(argv, "--permit")
    if permit == "reclaimed":
        sys.stderr.write("load-lock: permit no longer startable\n")
        return 69
    if not command:
        sys.stderr.write("load-lock: run requires a command after --\n")
        return 70
    # The real CLI owns the permit lifecycle around the job; here the caller
    # passes an already-released permit, so just run and pass the code through.
    completed = subprocess.run(  # noqa: S602 -- commands under test are shell strings ("exit 3", "env > f")
        command, shell=True, check=False
    )
    return completed.returncode


def main(argv) -> int:
    log_call(argv)
    state = load_state()
    verb = argv[0] if argv else ""
    if verb == "acquire":
        return acquire(argv, state)
    if verb == "release":
        return release(argv, state)
    if verb == "run":
        return run(argv)
    if verb == "wait":
        timeout = flag(argv, "--timeout") or 0
        emit(
            {
                "state": "still_queued",
                "position": 1,
                "request_id": flag(argv, "--id"),
                "waited_ms": int(timeout),
                "next_action": "Still queued; call wait_for_turn again.",
            }
        )
        return 68
    if verb == "status":
        if state.get("hang_status"):
            # The hang IS the behaviour under test; a separate process cannot see a
            # test-set Event at teardown, so the clock is the only way to hang.
            time.sleep(30)  # health: allow HX013 -- the hang is under test
        emit(
            {
                "pools": [
                    {
                        "name": "default",
                        "capacity": CAPACITY,
                        "used": state.get("used", 0),
                    }
                ]
            }
        )
        return 0
    if verb == "pending":
        emit({"agent": flag(argv, "--agent"), "offers": [], "queue": [], "paused": []})
        return 0
    sys.stderr.write(f"load-lock-stub: unsupported verb {verb!r}\n")
    return 70


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
