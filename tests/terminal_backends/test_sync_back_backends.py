"""Tests for backend-specific bulk download implementations and cleanup() wiring."""

import asyncio
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terminal_backends import ssh as ssh_env
from terminal_backends import modal as modal_env
from terminal_backends import daytona as daytona_env
from terminal_backends.ssh import SSHEnvironment

# ── SSH helpers ──────────────────────────────────────────────────────

@pytest.fixture
def ssh_mock_env(monkeypatch):
    """Create an SSHEnvironment with mocked connection/sync."""
    monkeypatch.setattr(ssh_env.shutil, "which", lambda _name: "/usr/bin/ssh")
    monkeypatch.setattr(ssh_env.SSHEnvironment, "_establish_connection", lambda self: None)
    monkeypatch.setattr(ssh_env.SSHEnvironment, "_detect_remote_home", lambda self: "/home/testuser")
    monkeypatch.setattr(ssh_env.SSHEnvironment, "_ensure_remote_dirs", lambda self: None)
    monkeypatch.setattr(ssh_env.SSHEnvironment, "init_session", lambda self: None)
    monkeypatch.setattr(
        ssh_env, "FileSyncManager",
        lambda **kw: type("M", (), {
            "sync": lambda self, **k: None,
            "sync_back": lambda self: None,
        })(),
    )
    return SSHEnvironment(host="example.com", user="testuser")

def _require_posix_tar():
    """Skip unless a POSIX tar and the tarfile data filter are available."""
    import inspect
    import os
    import shutil
    import tarfile

    if os.name != "posix" or shutil.which("tar") is None:
        pytest.skip("needs a POSIX tar")
    if "filter" not in inspect.signature(tarfile.TarFile.extractall).parameters:
        pytest.skip("tarfile without the data filter")

def _download_via_local_tar(ssh_mock_env, remote_home, dest):
    """Run _ssh_bulk_download with the SSH transport mocked: the remote shell
    string (its last argv element) executes locally, so the real tar builds
    the archive the production code path would receive over SSH."""
    ssh_mock_env._remote_home = str(remote_home)
    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        return real_run(cmd[-1], shell=True, stdout=kwargs.get("stdout"),
                        stderr=subprocess.PIPE, timeout=30, check=False)

    with patch.object(subprocess, "run", side_effect=fake_run):
        ssh_mock_env._ssh_bulk_download(dest)

# ── Modal helpers ────────────────────────────────────────────────────

def _make_mock_modal_env():
    """Create a minimal ModalEnvironment without calling __init__."""
    env = object.__new__(modal_env.ModalEnvironment)
    env._sandbox = MagicMock()
    env._worker = MagicMock()
    env._persistent = False
    env._task_id = "test"
    env._sync_manager = None
    return env

def _wire_modal_download(env, *, tar_bytes=b"fake-tar-data", exit_code=0):
    """Wire sandbox.exec.aio to return mock tar output for download tests.

    Returns the exec_calls list for assertion.
    """
    exec_calls = []

    async def mock_exec_fn(*args, **kwargs):
        exec_calls.append(args)
        proc = MagicMock()
        proc.stdout = MagicMock()
        proc.stdout.read = MagicMock()
        proc.stdout.read.aio = AsyncMock(return_value=tar_bytes)
        proc.wait = MagicMock()
        proc.wait.aio = AsyncMock(return_value=exit_code)
        return proc

    env._sandbox.exec = MagicMock()
    env._sandbox.exec.aio = mock_exec_fn

    def real_run_coroutine(coro, **kwargs):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()

    env._worker.run_coroutine = real_run_coroutine
    return exec_calls

# ── Daytona helpers ──────────────────────────────────────────────────

def _make_mock_daytona_env():
    """Create a minimal DaytonaEnvironment without calling __init__."""
    env = object.__new__(daytona_env.DaytonaEnvironment)
    env._sandbox = MagicMock()
    env._remote_home = "/root"
    env._sync_manager = None
    env._lock = __import__("threading").Lock()
    env._persistent = True
    env._task_id = "test"
    env._daytona = MagicMock()
    return env

# =====================================================================
# SSH bulk download
# =====================================================================

class TestSSHBulkDownload:
    """Unit tests for _ssh_bulk_download."""

    def test_ssh_bulk_download_runs_tar_over_ssh(self, ssh_mock_env, tmp_path):
        """subprocess.run command should include tar cf - over SSH."""
        dest = tmp_path / "backup.tar"

        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as mock_run:
            # open() will be called to write stdout; mock it to avoid actual file I/O
            ssh_mock_env._ssh_bulk_download(dest)

        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        cmd_str = " ".join(cmd)
        assert "tar cf -" in cmd_str
        assert "-C /" in cmd_str
        assert "home/testuser/.hermes" in cmd_str
        assert "ssh" in cmd_str
        assert "testuser@example.com" in cmd_str

    def test_ssh_bulk_download_tolerates_only_socket_ignored_exit_2(self, ssh_mock_env, tmp_path):
        """Live sockets are excluded up front, and an rc=2 whose stderr is solely
        'socket ignored' lines (a socket not named *.sock) does not fail the transfer."""
        dest = tmp_path / "backup.tar"
        stderr = b"tar: home/testuser/.hermes/gateway.sock: socket ignored\n"
        completed = subprocess.CompletedProcess([], 2, stderr=stderr)

        with patch.object(subprocess, "run", return_value=completed) as mock_run:
            ssh_mock_env._ssh_bulk_download(dest)  # must not raise

        assert "--exclude='*.sock'" in " ".join(mock_run.call_args[0][0])

    def test_ssh_bulk_download_excludes_bot_desktop(self, ssh_mock_env, tmp_path):
        """A sandboxed Bot Screen's browser profile (a running Chromium's SingletonSocket links
        out of the archive) never enters the tar, so the extract's data filter cannot refuse it."""
        dest = tmp_path / "backup.tar"

        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as mock_run:
            ssh_mock_env._ssh_bulk_download(dest)

        assert "--exclude=home/testuser/.hermes/bot-desktop" in " ".join(mock_run.call_args[0][0])

    def test_ssh_bulk_download_extracts_skills_with_live_browser_symlink(self, ssh_mock_env, tmp_path):
        """Real tar: with a live Chromium SingletonSocket (absolute symlink) inside
        bot-desktop/, the archive sync-back extracts carries unrelated skills edits and
        no bot-desktop entries, so extractall(filter="data") cannot refuse the whole tree.
        A remote home with spaces exercises the quoting of both tar operands."""
        import inspect
        import os
        import shutil
        import tarfile
        import tempfile

        if os.name != "posix" or shutil.which("tar") is None:
            pytest.skip("needs a POSIX tar")
        if "filter" not in inspect.signature(tarfile.TarFile.extractall).parameters:
            pytest.skip("tarfile without the data filter")

        remote_home = tmp_path / "home with spaces"
        hermes_dir = remote_home / ".hermes"
        (hermes_dir / "skills").mkdir(parents=True)
        (hermes_dir / "skills" / "keep.md").write_text("changed\n", encoding="utf-8")
        profile = hermes_dir / "bot-desktop" / "browser-profile"
        profile.mkdir(parents=True)
        (profile / "SingletonSocket").symlink_to("/tmp/.X11-unix/X0")
        (profile / "Cookies").write_bytes(b"jar")

        ssh_mock_env._remote_home = str(remote_home)
        dest = tmp_path / "backup.tar"
        real_run = subprocess.run

        def fake_run(cmd, **kwargs):
            # cmd is the ssh argv; its last element is the remote shell string.
            # Run that string locally so the real tar builds the archive.
            return real_run(cmd[-1], shell=True, stdout=kwargs.get("stdout"),
                            stderr=subprocess.PIPE, timeout=30, check=False)

        with patch.object(subprocess, "run", side_effect=fake_run):
            ssh_mock_env._ssh_bulk_download(dest)

        with tarfile.open(dest) as tar:
            names = tar.getnames()
            assert names
            assert all("bot-desktop" not in name for name in names)
            keep = [name for name in names if name.endswith("skills/keep.md")]
            assert keep
            keep_file = tar.extractfile(keep[0])
            assert keep_file is not None and keep_file.read() == b"changed\n"
            with tempfile.TemporaryDirectory() as staging:
                tar.extractall(staging, filter="data")  # the sync-back path: must not raise
                assert list(Path(staging).rglob("keep.md"))

    def test_ssh_bulk_download_still_fails_on_every_other_status(self, ssh_mock_env, tmp_path):
        """rc=1; rc=2 with a real error beside the socket line, with no diagnostic at all, or
        with 'socket ignored' merely inside a filename — all still raise."""
        from terminal_backends.environment import EnvironmentConnectionError
        dest = tmp_path / "backup.tar"
        failures = (
            subprocess.CompletedProcess([], 1, stderr=b"tar: home/testuser/.hermes/state.db: file changed as we read it"),
            subprocess.CompletedProcess([], 2, stderr=(b"tar: home/testuser/.hermes/gateway.sock: socket ignored\n"
                                                      b"tar: home/testuser/.hermes/state.db: Cannot open: Permission denied\n")),
            subprocess.CompletedProcess([], 2, stderr=b"\n"),
            subprocess.CompletedProcess([], 2, stderr=b"tar: socket ignored dir/state.db: Cannot open: Permission denied\n"),
        )
        for completed in failures:
            with patch.object(subprocess, "run", return_value=completed):
                with pytest.raises(EnvironmentConnectionError):
                    ssh_mock_env._ssh_bulk_download(dest)

    def test_ssh_bulk_download_active_browser_held_and_locked_files_sync_whole_tree(self, ssh_mock_env, tmp_path):
        """A live sandboxed Chromium holds its profile open (Cookies fd, LevelDB
        LOCK flock, SingletonSocket/Lock symlinks) while sync-back runs: the
        download must not raise, and the whole tree outside bot-desktop/ must
        still extract with the data filter."""
        import fcntl
        import tarfile
        import tempfile

        _require_posix_tar()

        remote_home = tmp_path / "home with spaces"
        hermes_dir = remote_home / ".hermes"
        (hermes_dir / "skills").mkdir(parents=True)
        (hermes_dir / "skills" / "keep.md").write_text("changed\n", encoding="utf-8")
        (hermes_dir / "config.yaml").write_text("model: x\n", encoding="utf-8")
        (hermes_dir / "memories").mkdir()
        (hermes_dir / "memories" / "note.md").write_text("remember\n", encoding="utf-8")

        profile = hermes_dir / "bot-desktop" / "browser-profile" / "Default"
        profile.mkdir(parents=True)
        (profile.parent / "SingletonSocket").symlink_to("/tmp/.X11-unix/X0")
        (profile.parent / "SingletonLock").symlink_to("sandboxhost-4242")
        (profile.parent / "SingletonCookie").write_text("1735689600deadbeef\n", encoding="utf-8")
        cookies = profile / "Cookies"
        cookies.write_bytes(b"jar")
        (profile / "LOCK").write_bytes(b"")

        dest = tmp_path / "backup.tar"
        cookies_fd = open(cookies, "r+b")  # the browser process holds the jar open
        lock_fd = open(profile / "LOCK", "r+b")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # LevelDB lock, held by the browser
            _download_via_local_tar(ssh_mock_env, remote_home, dest)  # must not raise
        finally:
            cookies_fd.close()
            lock_fd.close()

        with tarfile.open(dest) as tar:
            names = tar.getnames()
            assert names
            assert all("bot-desktop" not in name for name in names)
            with tempfile.TemporaryDirectory() as staging:
                tar.extractall(staging, filter="data")  # the sync-back path: must not raise
                extracted = {p.relative_to(staging).as_posix(): p.read_text(encoding="utf-8")
                             for p in Path(staging).rglob("*")
                             if p.is_file() and not p.name.startswith("._")}  # bsdtar AppleDouble files are binary
            assert any(path.endswith("skills/keep.md") and body == "changed\n"
                       for path, body in extracted.items())
            assert any(path.endswith("config.yaml") and body == "model: x\n"
                       for path, body in extracted.items())
            assert any(path.endswith("memories/note.md") and body == "remember\n"
                       for path, body in extracted.items())

    def test_ssh_bulk_download_normal_sandbox_without_bot_desktop_syncs_whole_tree(self, ssh_mock_env, tmp_path):
        """No regression for a normal sandbox (no Bot Screen at all): the whole
        .hermes tree syncs intact, including a file another process holds
        flocked — tar reads advisory-locked files, and sync-back must not
        require the holders to cooperate."""
        import fcntl
        import tarfile
        import tempfile

        _require_posix_tar()

        remote_home = tmp_path / "home with spaces"
        hermes_dir = remote_home / ".hermes"
        (hermes_dir / "skills").mkdir(parents=True)
        (hermes_dir / "skills" / "keep.md").write_text("changed\n", encoding="utf-8")
        (hermes_dir / "memories").mkdir()
        locked = hermes_dir / "memories" / "locked.md"
        locked.write_text("held\n", encoding="utf-8")
        assert not (hermes_dir / "bot-desktop").exists()

        dest = tmp_path / "backup.tar"
        lock_fd = open(locked, "r+b")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _download_via_local_tar(ssh_mock_env, remote_home, dest)  # must not raise
        finally:
            lock_fd.close()

        with tarfile.open(dest) as tar:
            names = tar.getnames()
            assert any(name.endswith("skills/keep.md") for name in names)
            assert any(name.endswith("memories/locked.md") for name in names)
            with tempfile.TemporaryDirectory() as staging:
                tar.extractall(staging, filter="data")  # the sync-back path: must not raise
                bodies = [p.read_text(encoding="utf-8") for p in Path(staging).rglob("*")
                          if p.is_file() and not p.name.startswith("._")]  # bsdtar AppleDouble files are binary
            assert "changed\n" in bodies
            assert "held\n" in bodies

    def test_ssh_bulk_download_exclusion_is_path_qualified_decoy_survives(self, ssh_mock_env, tmp_path):
        """The bot-desktop exclusion is anchored to .hermes/bot-desktop: a user's
        own skills/bot-desktop/ (a skill literally named bot-desktop) is NOT
        swallowed, while the live browser profile at the tree root is."""
        import tarfile
        import tempfile

        _require_posix_tar()

        remote_home = tmp_path / "home with spaces"
        hermes_dir = remote_home / ".hermes"
        decoy = hermes_dir / "skills" / "bot-desktop"
        decoy.mkdir(parents=True)
        (decoy / "SKILL.md").write_text("# decoy skill\n", encoding="utf-8")
        profile = hermes_dir / "bot-desktop" / "browser-profile"
        profile.mkdir(parents=True)
        (profile / "SingletonSocket").symlink_to("/tmp/.X11-unix/X0")

        dest = tmp_path / "backup.tar"
        _download_via_local_tar(ssh_mock_env, remote_home, dest)

        with tarfile.open(dest) as tar:
            names = tar.getnames()
            assert any(name.endswith("skills/bot-desktop/SKILL.md") for name in names)
            assert all("/.hermes/bot-desktop/" not in name and not name.endswith("/.hermes/bot-desktop")
                       for name in names)
            with tempfile.TemporaryDirectory() as staging:
                tar.extractall(staging, filter="data")  # the sync-back path: must not raise
                assert list(Path(staging).rglob("SKILL.md"))

class TestSSHCleanup:
    """Verify SSH cleanup() calls sync_back() before closing ControlMaster."""

    def test_ssh_cleanup_calls_sync_back_before_control_exit(self, monkeypatch):
        """sync_back() must run before the ControlMaster exit command."""
        monkeypatch.setattr(ssh_env.shutil, "which", lambda _name: "/usr/bin/ssh")
        monkeypatch.setattr(ssh_env.SSHEnvironment, "_establish_connection", lambda self: None)
        monkeypatch.setattr(ssh_env.SSHEnvironment, "_detect_remote_home", lambda self: "/home/u")
        monkeypatch.setattr(ssh_env.SSHEnvironment, "_ensure_remote_dirs", lambda self: None)
        monkeypatch.setattr(ssh_env.SSHEnvironment, "init_session", lambda self: None)

        call_order = []

        class TrackingSyncManager:
            def __init__(self, **kwargs):
                pass

            def sync(self, **kw):
                pass

            def sync_back(self):
                call_order.append("sync_back")

        monkeypatch.setattr(ssh_env, "FileSyncManager", TrackingSyncManager)

        env = SSHEnvironment(host="h", user="u")

        # Create a fake control socket so cleanup tries the SSH exit
        import tempfile
        with tempfile.NamedTemporaryFile(delete=False, suffix=".sock") as tmp:
            env.control_socket = Path(tmp.name)

        def mock_run(cmd, **kwargs):
            cmd_str = " ".join(cmd)
            if "-O" in cmd and "exit" in cmd_str:
                call_order.append("control_exit")
            return subprocess.CompletedProcess([], 0)

        with patch.object(subprocess, "run", side_effect=mock_run):
            env.cleanup()

        assert call_order.index("sync_back") < call_order.index("control_exit")

# =====================================================================
# Modal bulk download
# =====================================================================

class TestModalBulkDownload:
    """Unit tests for _modal_bulk_download."""

    def test_modal_bulk_download_command(self, tmp_path):
        """exec should be called with tar cf - -C /root/.hermes ."""
        env = _make_mock_modal_env()
        exec_calls = _wire_modal_download(env, tar_bytes=b"tar-content")
        dest = tmp_path / "backup.tar"

        env._modal_bulk_download(dest)

        assert len(exec_calls) == 1
        args = exec_calls[0]
        assert args[0] == "bash"
        assert args[1] == "-c"
        assert "tar cf -" in args[2]
        assert "-C / root/.hermes" in args[2]
        # Live sockets cannot be archived; exclude them like the SSH backend.
        assert "--exclude='*.sock'" in args[2]

class TestModalCleanup:
    """Verify Modal cleanup() calls sync_back() before terminate."""

    def test_modal_cleanup_calls_sync_back(self):
        """cleanup() should call sync_back() before sandbox.terminate."""
        env = _make_mock_modal_env()

        call_order = []
        sync_mgr = MagicMock()
        sync_mgr.sync_back = lambda: call_order.append("sync_back")
        env._sync_manager = sync_mgr

        # Mock terminate to track call order
        async def mock_terminate():
            pass

        env._sandbox.terminate = MagicMock()
        env._sandbox.terminate.aio = mock_terminate
        env._worker.run_coroutine = lambda coro, **kw: (
            call_order.append("terminate"),
            asyncio.new_event_loop().run_until_complete(coro),
        )
        env._worker.stop = lambda: None

        env.cleanup()

        assert "sync_back" in call_order
        assert call_order.index("sync_back") < call_order.index("terminate")

# =====================================================================
# Daytona bulk download
# =====================================================================

class TestDaytonaBulkDownload:
    """Unit tests for _daytona_bulk_download."""

    def test_daytona_bulk_download_creates_tar_and_downloads(self, tmp_path):
        """exec and download_file should both be called."""
        env = _make_mock_daytona_env()
        dest = tmp_path / "backup.tar"

        env._daytona_bulk_download(dest)

        # exec called twice: tar creation + rm cleanup
        assert env._sandbox.process.exec.call_count == 2
        tar_cmd = env._sandbox.process.exec.call_args_list[0][0][0]
        assert "tar cf" in tar_cmd
        # Live sockets cannot be archived; exclude them like the SSH backend.
        assert "--exclude='*.sock'" in tar_cmd
        # PID-suffixed temp path avoids collisions on sync_back retry
        assert "/tmp/.hermes_sync." in tar_cmd
        assert ".tar" in tar_cmd
        assert ".hermes" in tar_cmd

        cleanup_cmd = env._sandbox.process.exec.call_args_list[1][0][0]
        assert "rm -f" in cleanup_cmd
        assert "/tmp/.hermes_sync." in cleanup_cmd

        # download_file called once with the same PID-suffixed path
        env._sandbox.fs.download_file.assert_called_once()
        download_args = env._sandbox.fs.download_file.call_args[0]
        assert download_args[0].startswith("/tmp/.hermes_sync.")
        assert download_args[0].endswith(".tar")
        assert download_args[1] == str(dest)

    def test_daytona_bulk_download_uses_remote_home(self, tmp_path):
        """The tar command should use the env's _remote_home."""
        env = _make_mock_daytona_env()
        env._remote_home = "/home/daytona"
        dest = tmp_path / "backup.tar"

        env._daytona_bulk_download(dest)

        tar_cmd = env._sandbox.process.exec.call_args_list[0][0][0]
        assert "home/daytona/.hermes" in tar_cmd

class TestDaytonaCleanup:
    """Verify Daytona cleanup() calls sync_back() before stop."""

    def test_daytona_cleanup_calls_sync_back(self):
        """cleanup() should call sync_back() before sandbox.stop()."""
        env = _make_mock_daytona_env()

        call_order = []
        sync_mgr = MagicMock()
        sync_mgr.sync_back = lambda: call_order.append("sync_back")
        env._sync_manager = sync_mgr
        env._sandbox.stop = lambda: call_order.append("stop")

        env.cleanup()

        assert "sync_back" in call_order
        assert "stop" in call_order
        assert call_order.index("sync_back") < call_order.index("stop")

# =====================================================================
# FileSyncManager wiring: bulk_download_fn passed by each backend
# =====================================================================
