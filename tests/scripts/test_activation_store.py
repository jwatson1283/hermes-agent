"""hermes_bootstrap_python must resolve the tool store the way pm does.

Regression: scripts/_activation.sh:41 looked in "${HERMES_HOME:-$HOME/.hermes}/tools"
while pm/environments.py:store_root() folds a profile home back to its data root
through hermes_constants._hermes_root_of. Every agent and kanban worker runs with
HERMES_HOME=~/.hermes/profiles/<name>, so the shell looked in
<profile>/tools -- which does not exist -- and hermes_bootstrap_python returned
nothing, which made hermes_compose_env print "no bootstrap Python found" and
never produce the environment that puts the pinned pnpm on PATH.

The fix mirrors _hermes_root_of / profile_layout_root in the shell (which cannot
call Python here), so this suite asserts the shell against pm.environments.store_root
as well as against a literal expectation.
"""

from __future__ import annotations

import os
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
ACTIVATION = REPO_ROOT / "scripts/_activation.sh"
PYTHON_STORE_NAME = "python-3.14.9+test-darwin-arm64"


def _fake_python(store: Path) -> Path:
    """An executable satisfying the versioned-store glob, the way a real one does."""
    bin_dir = store / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    python = bin_dir / "python3"
    python.write_text("#!/bin/sh\nexit 0\n")
    python.chmod(python.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return python


def _store(root: Path) -> Path:
    """<root>/tools/<version>, where root is a data root."""
    return _fake_python(root / "tools" / PYTHON_STORE_NAME).parent.parent


def _bootstrap(repo: Path, *, home: Path, hermes_home: str | None, runtime_dir: str | None = None) -> str:
    """Run hermes_bootstrap_python in a clean bash with a fake HOME."""
    env = os.environ.copy()
    env["HOME"] = str(home)
    if hermes_home is None:
        env.pop("HERMES_HOME", None)
    else:
        env["HERMES_HOME"] = hermes_home
    if runtime_dir is None:
        env.pop("HERMES_RUNTIME_DIR", None)
    else:
        env["HERMES_RUNTIME_DIR"] = runtime_dir
    # A script file, not `bash -c`: the suite's live-system guard parses the
    # command string and misidentifies it as a gateway spawn.
    runner = repo.parent / "_run_bootstrap.sh"
    runner.write_text(f'. "{ACTIVATION}"\nhermes_bootstrap_python "$1"\n')
    runner.chmod(0o755)
    proc = subprocess.run(
        ["bash", str(runner), str(repo)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, (
        f"runner={runner!r}\nenv HOME={env.get('HOME')!r} HERMES_HOME={env.get('HERMES_HOME')!r}\n"
        f"stderr={proc.stderr!r}"
    )
    return proc.stdout.strip()


def _pm_store_root(repo: Path, *, home: Path, hermes_home: str) -> Path:
    """What pm says the store is, under the same fake HOME/HERMES_HOME."""
    runner = repo.parent / "_run_pm_store_root.py"
    runner.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "from pm.environments import store_root\n"
        "print(store_root(Path(sys.argv[1])))\n"
    )
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["HERMES_HOME"] = hermes_home
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, str(runner), str(repo)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    return Path(proc.stdout.strip())


@pytest.fixture(autouse=True)
def isolated_hermes_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the test process at a throwaway home.

    Keeps the suite's guards off the developer's real profile; the subprocesses
    under test get their own HOME/HERMES_HOME via their env dicts.
    """
    home = tmp_path / "process-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_RUNTIME_DIR", raising=False)
    return home


@pytest.fixture(autouse=True)
def stub_cli_launcher_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the live-system guard's launcher-name probe off the real home.

    The guard calls ``pm.environments.cli_launcher_names()`` on every subprocess
    it inspects to decide whether the command is a hermes CLI invocation; that
    helper reads the real ~/.hermes/manifest.json, which the home-I/O guard
    refuses in-process. Stub it with the launcher names it would report -- the
    probe then still classifies real hermes commands and still lets inert
    ones through, without touching the developer's home.
    """
    import gateway.status

    monkeypatch.setattr(
        gateway.status,
        "cli_launcher_names",
        lambda: frozenset({"hermes", "hermes-gateway", "hermes-dashboard", "hermes-serve"}),
    )


@pytest.fixture
def work(tmp_path: Path) -> Path:
    """A neutral scratch dir.

    pytest's tmp_path carries the test node id; the suite's live-system guard
    reads a command string containing "hermes" as a hermes CLI invocation and
    resolves the project root that way. Keep scratch paths free of that word --
    the fake HOME goes through env, never a command line.
    """
    holder = tempfile.TemporaryDirectory(prefix="activation-store-")
    yield Path(holder.name)
    holder.cleanup()


@pytest.fixture
def bare_repo(work: Path) -> Path:
    """A checkout with no .venv and no sibling tools/ (a git worktree's shape)."""
    repo = work / "repo"
    repo.mkdir()
    return repo


def test_profile_hermes_home_uses_the_data_root_tools(work: Path, bare_repo: Path) -> None:
    data_root = work / "home" / ".hermes"
    expected = _store(data_root)
    # Decoy: a tools/ inside the profile itself. The broken rule found this.
    decoy = _store(data_root / "profiles" / "sparks")

    result = _bootstrap(
        bare_repo,
        home=work / "home",
        hermes_home=str(data_root / "profiles" / "sparks"),
    )

    assert result == str(expected / "bin" / "python3")
    assert result != str(decoy / "bin" / "python3")


def test_root_hermes_home_uses_root_tools(work: Path, bare_repo: Path) -> None:
    data_root = work / "home" / ".hermes"
    expected = _store(data_root)

    result = _bootstrap(
        bare_repo,
        home=work / "home",
        hermes_home=str(data_root),
    )

    assert result == str(expected / "bin" / "python3")


def test_unset_hermes_home_uses_home_tools(work: Path, bare_repo: Path) -> None:
    data_root = work / "home" / ".hermes"
    expected = _store(data_root)

    result = _bootstrap(bare_repo, home=work / "home", hermes_home=None)

    assert result == str(expected / "bin" / "python3")


def test_repo_venv_still_wins(work: Path, bare_repo: Path) -> None:
    data_root = work / "home" / ".hermes"
    _store(data_root)
    venv_python = bare_repo / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("#!/bin/sh\nexit 0\n")
    venv_python.chmod(0o755)

    result = _bootstrap(
        bare_repo,
        home=work / "home",
        hermes_home=str(data_root / "profiles" / "sparks"),
    )

    assert result == str(venv_python)


def test_repo_local_tools_still_win_over_the_data_root(work: Path, bare_repo: Path) -> None:
    """$repo/../tools stays ahead of the data-root store; that order is intentional."""
    data_root = work / "home" / ".hermes"
    _store(data_root)
    # The shell echoes the candidate literally (repo/../tools/...); compare resolved.
    expected = _store(work)
    assert (expected / "bin" / "python3").exists()

    result = _bootstrap(
        bare_repo,
        home=work / "home",
        hermes_home=str(data_root / "profiles" / "sparks"),
    )

    assert Path(result).resolve() == (expected / "bin" / "python3").resolve()


def test_runtime_dir_still_wins(work: Path, bare_repo: Path) -> None:
    data_root = work / "home" / ".hermes"
    _store(data_root)
    # HERMES_RUNTIME_DIR names the tools directory itself, like a data root's tools/.
    runtime_root = work / "runtime"
    expected = _store(runtime_root)
    runtime_dir = runtime_root / "tools"

    result = _bootstrap(
        bare_repo,
        home=work / "home",
        hermes_home=str(data_root / "profiles" / "sparks"),
        runtime_dir=str(runtime_dir),
    )

    assert result == str(expected / "bin" / "python3")


def test_runtime_dir_without_python_falls_through_to_the_store(work: Path, bare_repo: Path) -> None:
    data_root = work / "home" / ".hermes"
    expected = _store(data_root)
    # An empty tools dir: no interpreter there, so the store is consulted.
    runtime_root = work / "runtime"
    (runtime_root / "tools").mkdir(parents=True)

    result = _bootstrap(
        bare_repo,
        home=work / "home",
        hermes_home=str(data_root / "profiles" / "sparks"),
        runtime_dir=str(runtime_root / "tools"),
    )

    assert result == str(expected / "bin" / "python3")


def test_custom_root_profile_uses_the_custom_root_tools(work: Path, bare_repo: Path) -> None:
    root = work / "customroot"
    expected = _store(root)

    result = _bootstrap(
        bare_repo,
        home=work / "home",
        hermes_home=str(root / "profiles" / "sparks"),
    )

    assert result == str(expected / "bin" / "python3")


def test_custom_root_that_is_not_a_profile_keeps_its_own_tools(work: Path, bare_repo: Path) -> None:
    root = work / "customroot"
    expected = _store(root)

    result = _bootstrap(
        bare_repo,
        home=work / "home",
        hermes_home=str(root),
    )

    assert result == str(expected / "bin" / "python3")


@pytest.mark.parametrize(
    "home_name",
    [".hermes", ".hermes/profiles/sparks", "elsewhere/profiles/sparks", "elsewhere"],
)
def test_shell_agrees_with_pm_store_root(work: Path, bare_repo: Path, home_name: str) -> None:
    """The shell's store must equal pm.environments.store_root() for the same HERMES_HOME."""
    home = work / "home"
    parts = home_name.split("/")
    # <root>/profiles/<name> folds to <root>; a plain root keeps its own tools.
    data_root = home / "/".join(parts[:-2]) if len(parts) > 2 and parts[-2] == "profiles" else home / home_name
    _store(data_root)

    hermes_home = str(data_root if "/" not in home_name else home / home_name)
    result = _bootstrap(bare_repo, home=home, hermes_home=hermes_home)
    expected = _pm_store_root(bare_repo, home=home, hermes_home=hermes_home) / PYTHON_STORE_NAME / "bin" / "python3"

    assert result == str(expected)


# --- criterion 3: `activate` in a worktree must not silently spend ~1 GB ---
#
# A linked worktree has its own install key (sha256 of its path), so it cannot
# share the main checkout's install. With no install for it, setup-hermes.sh
# builds a fresh ~1 GB one -- invisible from `source ./activate` on a nearly
# full disk. The warning must appear before setup runs, and must not appear
# when the install already exists or when the repo is not a linked worktree.


@pytest.fixture
def repo_with_linked_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """A throwaway repo plus a linked worktree of it (gitdir under .git/worktrees/)."""
    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test"], check=True)
    (seed / "f.txt").write_text("x\n")
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-qm", "init"], check=True)
    worktree = tmp_path / "wt"
    subprocess.run(["git", "-C", str(seed), "worktree", "add", "-q", str(worktree)], check=True)
    for repo in (seed, worktree):
        # Stand-in for setup-hermes.sh: proves sync ran, installs nothing.
        setup = repo / "setup-hermes.sh"
        setup.write_text("#!/bin/sh\necho SETUP-RAN >&2\nexit 0\n")
        setup.chmod(0o755)
    return seed, worktree


def _run_sync(
    work: Path, repo: Path, state_dir: Path | None, extra: str = ""
) -> subprocess.CompletedProcess[str]:
    """Run hermes_sync with a stubbed bootstrap python and a fake install state dir.

    The stub answers pm.environments.install_state_dir with `state_dir` (or
    nothing, when state_dir is None), so the probe runs for real but no install
    is ever built.
    """
    fake_bin = work / "bin"
    fake_bin.mkdir(exist_ok=True)
    fake_py = fake_bin / "python3"
    fake_py.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = "-c" ]; then printf \'%s\\n\' {shlex.quote(str(state_dir or ""))}; '
        f'else printf \'%s\\n\' "$0"; fi\n'
    )
    fake_py.chmod(0o755)
    runner = work / "_run_sync.sh"
    runner.write_text(
        f'. "{ACTIVATION}"\n'
        "hermes_bootstrap_python() { printf '%s\\n' \"$FAKE_PY\"; }\n"
        f"export FAKE_PY={shlex.quote(str(fake_py))}\n"
        f"{extra}\n"
        f"hermes_sync {shlex.quote(str(repo))}\n"
    )
    runner.chmod(0o755)
    env = os.environ.copy()
    env["HOME"] = str(work / "home")
    env["HERMES_HOME"] = str(work / "home" / ".hermes")
    env.pop("HERMES_RUNTIME_DIR", None)
    return subprocess.run(
        ["bash", str(runner)], capture_output=True, text=True, env=env, check=False
    )


def test_linked_worktree_without_install_warns_before_setup(
    work: Path, repo_with_linked_worktree: tuple[Path, Path]
) -> None:
    _, worktree = repo_with_linked_worktree
    result = _run_sync(work, worktree, state_dir=work / "installs" / "absent")

    assert result.returncode == 0
    assert "warning:" in result.stderr
    assert "linked git worktree" in result.stderr
    assert "~1 GB" in result.stderr
    # The warning is up front: before setup spends anything.
    assert result.stderr.index("warning:") < result.stderr.index("SETUP-RAN")


def test_linked_worktree_with_install_does_not_warn(
    work: Path, repo_with_linked_worktree: tuple[Path, Path]
) -> None:
    _, worktree = repo_with_linked_worktree
    state = work / "installs" / "0011223344556677"
    state.mkdir(parents=True)

    result = _run_sync(work, worktree, state_dir=state)

    assert result.returncode == 0
    assert "warning:" not in result.stderr
    assert "SETUP-RAN" in result.stderr


def test_non_linked_repo_does_not_warn(
    work: Path, repo_with_linked_worktree: tuple[Path, Path]
) -> None:
    seed, _ = repo_with_linked_worktree
    result = _run_sync(work, seed, state_dir=work / "installs" / "absent")

    assert result.returncode == 0
    assert "warning:" not in result.stderr
    assert "SETUP-RAN" in result.stderr