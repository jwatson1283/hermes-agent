"""``version_info._run_bounded`` deadline guarantees (#151943 F3).

On Windows, ``subprocess.run(capture_output=True, timeout=N)`` is not a hard
bound: CPython re-enters ``communicate()`` after ``kill()``, which blocks until
every pipe writer closes — a grandchild inheriting stdout (the mingw ``git.exe``
wrapper does) defeats the timeout indefinitely. ``_run_bounded`` redirects
stdout to a temp file and bounds ``wait()``/reap explicitly, on every platform.

The grandchild cases run cross-platform against ``_run_bounded`` (the tempfile
design is what makes them pass anywhere). The literal
``subprocess.run(capture_output=True, timeout=...)`` hazard is Windows-only —
POSIX takes the ``process.wait()`` branch there — so that variant is gated to
win32 with a documented skip; a green POSIX run would prove nothing about it.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import version_info

_GRANDCHILD_SCRIPT = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
time.sleep(20)
"""

_SLEEP_SCRIPT = "import time; time.sleep(20)"

# A tracked tree: the grandchild records its own pid and keeps appending to a tick
# file, so "is it still running?" is answered by behaviour instead of by a pid check
# (no PID-reuse window, no zombie ambiguity).
_TRACKED_GRANDCHILD = """
import os, sys, time
pidfile, tick = sys.argv[1], sys.argv[2]
with open(pidfile, "w") as fh:
    fh.write(str(os.getpid()))
while True:
    with open(tick, "a") as fh:
        fh.write("x")
    time.sleep(0.05)
"""

_TRACKED_PARENT = """
import os, sys, subprocess, time
pidfile, tick = sys.argv[1], sys.argv[2]
here = os.path.dirname(os.path.abspath(__file__))
subprocess.Popen([sys.executable, os.path.join(here, "grand_tick.py"), pidfile, tick])
time.sleep(20)
"""


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def _write_tracked_tree(tmp_path: Path) -> tuple[str, Path, Path]:
    (tmp_path / "grand_tick.py").write_text(_TRACKED_GRANDCHILD, encoding="utf-8")
    parent = tmp_path / "parent.py"
    parent.write_text(_TRACKED_PARENT, encoding="utf-8")
    return str(parent), tmp_path / "grand.pid", tmp_path / "grand.tick"


def _wait_for_pid(pidfile: Path, timeout: float = 5.0) -> int | None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        text = pidfile.read_text().strip() if pidfile.exists() else ""
        if text:
            return int(text)
        time.sleep(0.02)
    return None


def _size(path: Path) -> int:
    return path.stat().st_size if path.exists() else 0


def _pid_running(pid: int) -> bool:
    """True when *pid* is a live process; a zombie counts as dead."""
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil is a hard dependency of this repo
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


class TestRunBounded:
    def test_captures_stdout_and_exit_code(self, tmp_path):
        ran = version_info._run_bounded(_py("print('ok')"), cwd=str(tmp_path))
        assert ran is not None
        returncode, stdout = ran
        assert returncode == 0
        assert stdout.strip() == "ok"

    def test_nonzero_exit_is_returned_not_raised(self, tmp_path):
        ran = version_info._run_bounded(
            _py("import sys; print('bad'); sys.exit(3)"), cwd=str(tmp_path))
        assert ran is not None
        returncode, stdout = ran
        assert returncode == 3
        assert stdout.strip() == "bad"

    def test_missing_executable_returns_none(self, tmp_path):
        missing = str(tmp_path / "no-such-executable-hermes-test")
        assert version_info._run_bounded([missing], cwd=str(tmp_path)) is None

    def test_enforces_deadline_on_sleeping_child(self, tmp_path):
        started = time.monotonic()
        ran = version_info._run_bounded(_py(_SLEEP_SCRIPT), cwd=str(tmp_path), timeout=0.5)
        elapsed = time.monotonic() - started
        assert ran is None
        # Deadline (0.5 s) + bounded reap (2 s): must return promptly, not in 20 s.
        assert elapsed < 6.0

    def test_deadline_survives_pipe_holding_grandchild(self, tmp_path):
        """The F3 shape: direct child killed at the deadline, grandchild still
        holding the inherited stdout. With a pipe this blocks in communicate()
        (Windows) — with the tempfile redirect, wait() only waits for the
        direct child, so the bound holds."""
        started = time.monotonic()
        ran = version_info._run_bounded(
            _py(_GRANDCHILD_SCRIPT), cwd=str(tmp_path), timeout=1.0)
        elapsed = time.monotonic() - started
        assert ran is None
        assert elapsed < 6.0

    def test_timeout_kills_the_child_tree(self, tmp_path):
        """Cleanup is a separate guarantee from the deadline (#151943 M1).

        ``proc.kill()`` bounded the wait but leaked the tree: what git starts
        (``git-remote-https``, credential helpers, hook children) kept running with
        the repo's lock files still held. The grandchild here inherits stdout and
        keeps appending to a tick file, so "still running" is answered by behaviour
        rather than by a pid lookup.
        """
        parent, pidfile, tick = _write_tracked_tree(tmp_path)
        started = time.monotonic()
        ran = version_info._run_bounded(
            [sys.executable, parent, str(pidfile), str(tick)], cwd=str(tmp_path), timeout=1.5)
        assert ran is None
        assert time.monotonic() - started < 6.0, "the deadline must not wait on the tree"
        pid = _wait_for_pid(pidfile)
        assert pid is not None, "the grandchild never started: the harness raced the timeout"
        before = _size(tick)
        for _ in range(40):
            if _size(tick) != before:
                break
            time.sleep(0.05)
        assert _size(tick) == before, "the grandchild is still running: its tick file keeps growing"
        assert not _pid_running(pid), f"grandchild pid {pid} survived the timeout"

    def test_output_is_capped(self, tmp_path):
        ran = version_info._run_bounded(
            _py("print('x' * 2_000_000)"), cwd=str(tmp_path), timeout=10.0)
        assert ran is not None
        returncode, stdout = ran
        assert returncode == 0
        assert len(stdout.encode("utf-8", errors="replace")) <= version_info._GIT_OUTPUT_CAP_BYTES


@pytest.mark.skipif(
    sys.platform != "win32",
    reason=(
        "F3 (#151943): subprocess.run(capture_output=True, timeout=N) re-enters "
        "communicate() after kill() only on Windows; POSIX takes the "
        "process.wait() branch, so a POSIX pass proves nothing about the "
        "hazard. The cross-platform guard is _run_bounded above."
    ),
)
def test_windows_run_bounded_grandchild_deadline(tmp_path):
    """On Windows the shipped helper must hold its deadline against a
    pipe-holding grandchild — the exact shape that defeats
    subprocess.run(..., timeout=N)."""
    started = time.monotonic()
    ran = version_info._run_bounded(
        _py(_GRANDCHILD_SCRIPT), cwd=str(tmp_path), timeout=1.0)
    elapsed = time.monotonic() - started
    assert ran is None
    assert elapsed < 6.0


class TestRunGitDelegation:
    def test_disable_env_short_circuits_without_spawning(self, tmp_path, monkeypatch):
        calls: list = []
        monkeypatch.setattr(
            version_info, "_run_bounded",
            lambda *a, **k: calls.append((a, k)) or (0, "abc\n"))
        monkeypatch.setattr(version_info, "_git_unusable", lambda cwd=None: False)
        monkeypatch.setenv("HERMES_DISABLE_GIT_PROVENANCE", "1")

        assert version_info._run_git(tmp_path, "rev-parse", "HEAD") is None
        assert calls == []

    def test_run_git_delegates_and_filters_exit(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HERMES_DISABLE_GIT_PROVENANCE", raising=False)
        monkeypatch.setattr(version_info, "_git_unusable", lambda cwd=None: False)

        monkeypatch.setattr(version_info, "_run_bounded", lambda *a, **k: (0, " abc123\n"))
        assert version_info._run_git(tmp_path, "rev-parse", "HEAD") == "abc123"

        monkeypatch.setattr(version_info, "_run_bounded", lambda *a, **k: (1, "abc123\n"))
        assert version_info._run_git(tmp_path, "rev-parse", "HEAD") is None

        monkeypatch.setattr(version_info, "_run_bounded", lambda *a, **k: None)
        assert version_info._run_git(tmp_path, "rev-parse", "HEAD") is None
