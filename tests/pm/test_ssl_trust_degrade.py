"""Truststore injection must degrade, never abort a PM entry point.

The reported failure (issue #150097): a PM worker and launcher died at startup
with ``AttributeError`` on ``truststore.inject_into_ssl``, before answering a
single request. Both entry points now route through :func:`pm.ssl_trust.install`,
which falls back to OpenSSL's default trust paths and keeps going.

The stub below is synthetic. Genuine truststore 0.10.4 from PyPI does export
``inject_into_ssl``; the stub models a runtime where the attribute is absent —
a stripped or misbuilt build, or a version older than 0.6.0, when the API did
not exist yet. That is the failure shape to guard against, not a claim about
any particular released wheel. The same stub also models builds that are
invalid in other ways: a package that raises while importing (a truncated
wheel or a broken extension — not an ``ImportError``), an
``inject_into_ssl`` that exists but is not callable, and one with the wrong
signature. The liveness tests drive a worker through several requests after a
degraded startup, so "still running" is observed between requests rather than
inferred from one answer.

These tests drive the real entry points in subprocesses, with a stub
``truststore`` ahead of the real package on ``PYTHONPATH``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[2]
WORKER = REPO / "pm" / "worker.py"
LAUNCH = REPO / "pm" / "launch.py"


def _stub(tmp_path: Path, *, inject: bool = False, missing: bool = False,
          not_callable: bool = False, raises: str | None = None,
          broken_import: bool = False, bad_signature: bool = False,
          marker: Path | None = None) -> Path:
    """A ``truststore`` package placed ahead of the real one on PYTHONPATH.

    ``inject=False`` models a build where the module imports but exposes no
    ``inject_into_ssl`` (stripped, misbuilt, or older than 0.6.0).
    ``not_callable=True`` models an attribute that exists but is not a callable.
    ``raises='RuntimeError'`` models a callable that rejects the call at runtime
    — a misbuild or a platform rejection — instead of raising on attribute
    access. ``missing=True`` models no usable truststore at all: the import
    itself fails. ``broken_import=True`` models a package whose *import* fails
    with something other than ``ImportError`` — a truncated or misbuilt wheel
    that blows up while loading. ``bad_signature=True`` models an API that is
    callable but not the one this runtime calls (it requires an argument).
    ``marker=path`` makes a successful injection drop a file, so a test can see
    that the process under test really ran it.
    """
    shape = ("missing" if missing else "broken_import" if broken_import
             else "bad_signature" if bad_signature else "not_callable" if not_callable
             else "raises" if raises else "inject" if inject else "bare")
    root = tmp_path / f"fake_truststore_{shape}"
    package = root / "truststore"
    package.mkdir(parents=True)
    if missing:
        (package / "__init__.py").write_text('raise ImportError("no truststore available")\n')
    elif broken_import:
        (package / "__init__.py").write_text(
            'raise RuntimeError("broken build: not importable at all")\n'
        )
    else:
        body = "__version__ = '0.10.4-shaped-stub-150097'\n"
        if marker is not None:
            body += "from pathlib import Path as _Path\n"
        if inject:
            # Behave enough like truststore 0.10.5 that the success path is real:
            # patching ssl.SSLContext is the observable effect of injection.
            body += (
                "import ssl as _ssl\n"
                "\n"
                "_calls = 0\n"
                "\n"
                "class _PatchedSSLContext:\n"
                "    pass\n"
                "\n"
                "def inject_into_ssl():\n"
                "    global _calls\n"
                "    _calls += 1\n"
                "    _ssl.SSLContext = _PatchedSSLContext\n"
            )
            if marker is not None:
                body += f"    _Path({str(marker)!r}).write_text('injected\\n')\n"
        elif not_callable:
            body += "inject_into_ssl = 'not callable'\n"
        elif bad_signature:
            body += "def inject_into_ssl(required):\n    pass\n"
        elif raises:
            body += (
                "def inject_into_ssl():\n"
                f"    raise {raises}('simulated injection failure')\n"
            )
        (package / "__init__.py").write_text(body, encoding="utf-8")
    return root


def _truststore_absent_blocker(tmp_path: Path) -> Path:
    """A PYTHONPATH dir that removes ``truststore`` from the import system.

    A stub package that raises ImportError still proves the import fails; this
    makes the package genuinely absent, so the launcher sees the real
    "No module named 'truststore'" and takes the guard's no-usable-truststore
    path rather than an attribute mismatch.
    """
    root = tmp_path / "truststore_absent"
    root.mkdir()
    (root / "sitecustomize.py").write_text(
        """import sys


class _AbsentTruststore:
    def find_spec(self, name, path=None, target=None):
        if name == "truststore" or name.startswith("truststore."):
            raise ModuleNotFoundError(f"No module named {name!r}")
        return None


sys.meta_path.insert(0, _AbsentTruststore())
""",
        encoding="utf-8",
    )
    return root


def _child_env(stub: Path | None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("PYTHON", "UV_"))}
    if stub is not None:
        env["PYTHONPATH"] = str(stub)
    return env


def _worker_request(request_id: int = 1) -> dict:
    """One well-formed request that never reaches a network call.

    The operation name is deliberately unknown: the worker must still answer it,
    which proves it got past startup and into the request loop.
    """
    return {
        "id": request_id,
        "context": {"repo": str(REPO), "lockfile": str(REPO / "pm" / "lock.json")},
        "operation": "no_such_operation_for_test",
        "arguments": {},
        "callbacks": [],
        "packages": [],
    }


def _run_entry(entry: Path, *, stub: Path | None, stdin: str = "",
               args: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(entry), *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        cwd=REPO,
        env=_child_env(stub),
    )


def _answer(proc: subprocess.CompletedProcess[str]) -> dict:
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f"entry produced no result; stderr: {proc.stderr}"
    return json.loads(lines[0])


def _run_worker_requests(stub: Path, count: int) -> tuple[list[dict], int, str]:
    """Drive *count* requests through one worker process, keeping it shared.

    A request without an ``environment`` ends the worker after one answer (a
    worker of its own); a shared worker carries it and loops, which is how the
    client keeps one process alive for a block of requests. Driving that path
    makes "the worker is still running" observable between requests instead of
    inferred from a single answer.
    """
    proc = subprocess.Popen(
        [sys.executable, "-B", str(WORKER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=REPO,
        env=_child_env(stub),
    )
    answers: list[dict] = []
    try:
        for index in range(1, count + 1):
            request = _worker_request(index)
            request["environment"] = {}
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps(request) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            assert line.strip(), f"worker gave no answer for request {index}"
            answers.append(json.loads(line))
            assert proc.poll() is None, f"worker exited before serving request {index}"
        assert proc.stdin is not None
        proc.stdin.close()
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
    stderr = proc.stderr.read() if proc.stderr is not None else ""
    return answers, proc.returncode, stderr


# --- the shared installer --------------------------------------------------
# In-process this would patch ssl.SSLContext for the whole session, so each case
# runs in a child — the same reason tests/agent/test_ssl_verify.py does.

INSTALL_PROBE = """
import ssl
import sys

try:
    import truststore
except Exception as exc:  # no truststore at all
    truststore = None
    print("truststore import failed:", exc)
else:
    print("truststore:", truststore.__file__)

original = ssl.SSLContext
from pm.ssl_trust import install

ok = install()
print("install returned:", ok)
print("ssl context patched:", ssl.SSLContext is not original)
"""


def _broken_agent_prefix() -> str:
    """Make ``import agent`` fail at the finder level, as a broken tree would."""
    return (
        "import sys\n"
        "class _BlockAgent:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'agent' or name.startswith('agent.'):\n"
        "            raise RuntimeError('agent package is broken on purpose')\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockAgent())\n"
    )


def _staged_agent_blocker() -> str:
    """Block the top-level ``agent`` package the way a staged tree lacks it.

    A staged PM tree ships only ``pm/``, so ``import agent`` fails with
    ModuleNotFoundError(name='agent') — the one quiet case. Blocking via
    sys.modules['agent'] = None instead would raise a plain ImportError and be
    mistaken for a broken tree, so the simulation must match reality.
    """
    return (
        "import sys\n"
        "class _BlockAgent:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'agent' or name.startswith('agent.'):\n"
        "            raise ModuleNotFoundError(\"No module named 'agent'\", name='agent')\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockAgent())\n"
    )


def _fake_agent_module(tmp_path: Path, body: str) -> str:
    """A fake ``agent.ssl_verify`` placed first on sys.path for the probe.

    Used to model an application tree that imports but misbehaves at runtime,
    or that blows up on an optional dependency at module scope.
    """
    root = tmp_path / "fake_agent"
    (root / "agent").mkdir(parents=True)
    (root / "agent" / "__init__.py").write_text("", encoding="utf-8")
    (root / "agent" / "ssl_verify.py").write_text(body, encoding="utf-8")
    return f"import sys; sys.path.insert(0, {str(root)!r})"


def _run_install_probe(*, stub: Path | None, block_agent: bool = False,
                       prefix: str = "") -> subprocess.CompletedProcess[str]:
    header = ""
    if block_agent:
        header = _staged_agent_blocker()
    code = header + prefix + INSTALL_PROBE
    return subprocess.run(
        [sys.executable, "-B", "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=REPO,
        env=_child_env(stub),
    )


def test_install_degrades_when_truststore_has_no_inject_into_ssl(tmp_path):
    """The absent-API shape: module imports, no inject_into_ssl — warn, fall back, keep going."""
    proc = _run_install_probe(stub=_stub(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "install returned: False" in proc.stdout
    assert "ssl context patched: False" in proc.stdout
    # The application tier reports the API mismatch itself; the guard catches it.
    assert "truststore injection failed" in proc.stderr
    assert "has no attribute 'inject_into_ssl'" in proc.stderr
    assert "falling back to OpenSSL's default trust paths" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_install_degrades_when_truststore_is_absent(tmp_path):
    """Same guard, other failure mode: no importable truststore at all."""
    proc = _run_install_probe(stub=_stub(tmp_path, missing=True))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "install returned: False" in proc.stdout
    assert "ssl context patched: False" in proc.stdout
    assert "truststore unavailable" in proc.stderr


def test_install_degrades_when_inject_into_ssl_is_not_callable(tmp_path):
    """An API that exists but is not callable is still an API mismatch: degrade."""
    proc = _run_install_probe(stub=_stub(tmp_path, not_callable=True))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "install returned: False" in proc.stdout
    assert "ssl context patched: False" in proc.stdout
    assert "truststore injection failed" in proc.stderr
    assert "not callable" in proc.stderr
    assert "falling back to OpenSSL's default trust paths" in proc.stderr


@pytest.mark.parametrize("exc_type", ["RuntimeError", "OSError", "ValueError"])
def test_install_degrades_when_injection_raises(tmp_path, exc_type):
    """A callable that rejects the call at runtime is still an injection failure."""
    proc = _run_install_probe(stub=_stub(tmp_path, raises=exc_type))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "install returned: False" in proc.stdout
    assert "ssl context patched: False" in proc.stdout
    assert "truststore injection failed" in proc.stderr
    assert "simulated injection failure" in proc.stderr
    assert "falling back to OpenSSL's default trust paths" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_install_falls_back_when_the_application_tier_is_broken(tmp_path):
    """A broken agent/ssl_verify must not take the worker down: direct guard takes over."""
    proc = _run_install_probe(stub=_stub(tmp_path, inject=True),
                              prefix=_broken_agent_prefix())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "install returned: True" in proc.stdout
    assert "ssl context patched: True" in proc.stdout
    assert "application trust installer is broken" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_install_falls_back_when_the_app_tier_raises_at_runtime(tmp_path):
    """The app tree imports fine but its installer blows up when called:
    warn, fall back to the direct guard, still inject."""
    prefix = _fake_agent_module(
        tmp_path,
        "def install_truststore():\n"
        "    raise RuntimeError('app tier blew up at runtime')\n",
    )
    proc = _run_install_probe(stub=_stub(tmp_path, inject=True), prefix=prefix)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "install returned: True" in proc.stdout
    assert "ssl context patched: True" in proc.stdout
    assert "application trust installer failed" in proc.stderr
    assert "trying the direct guarded install" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_install_returns_app_tier_false_without_direct_fallback(tmp_path):
    """A False from the app tier is final: no direct fallback, no second warning.

    Pins the corrected install() docstring: the direct guarded install is
    reached when the app tier is missing or raises, not when it declines with
    False. If a future change re-added the fallback, the marker and the
    'trying the direct guarded install' warning would appear here.
    """
    prefix = _fake_agent_module(
        tmp_path,
        """def install_truststore():
    return False
""",
    )
    stub = _stub(tmp_path, inject=True, marker=tmp_path / "direct-guard-ran")
    proc = _run_install_probe(stub=stub, prefix=prefix)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "install returned: False" in proc.stdout
    assert "ssl context patched: False" in proc.stdout
    assert not (tmp_path / "direct-guard-ran").exists(), (
        "the direct guard must not run when the application tier returns False"
    )
    assert "trying the direct guarded install" not in proc.stderr
    assert "Traceback" not in proc.stderr


def test_install_survives_both_tiers_broken(tmp_path):
    """App tier broken AND direct truststore broken: still total, still False."""
    proc = _run_install_probe(stub=_stub(tmp_path, broken_import=True),
                              prefix=_broken_agent_prefix())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "install returned: False" in proc.stdout
    assert "ssl context patched: False" in proc.stdout
    assert "application trust installer is broken" in proc.stderr
    assert "truststore unavailable or unusable" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_install_warns_when_the_app_tree_is_missing_an_optional_dependency(tmp_path):
    """A broken app tree (optional dependency missing at module scope) must
    warn loudly, not stay quiet like the staged case — otherwise a real fault
    is invisible."""
    prefix = _fake_agent_module(
        tmp_path,
        "import definitely_missing_optional_dep\n"
        "def install_truststore():\n"
        "    return True\n",
    )
    proc = _run_install_probe(stub=_stub(tmp_path, inject=True), prefix=prefix)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "install returned: True" in proc.stdout
    assert "application trust installer is broken" in proc.stderr
    assert "definitely_missing_optional_dep" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_install_succeeds_and_patches_the_default_context(tmp_path):
    """The success path: real 0.10.5 installs and patches ssl.SSLContext."""
    proc = _run_install_probe(stub=None)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "install returned: True" in proc.stdout
    assert "ssl context patched: True" in proc.stdout
    assert "falling back" not in proc.stderr


def test_staged_tree_without_agent_uses_the_direct_guard(tmp_path):
    """A staged PM tree ships only pm/ — the direct guarded call still installs."""
    proc = _run_install_probe(stub=_stub(tmp_path, inject=True), block_agent=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "install returned: True" in proc.stdout
    assert "ssl context patched: True" in proc.stdout
    assert proc.stderr == "", f"staged runtime logged: {proc.stderr}"


def test_staged_tree_without_agent_degrades_on_a_broken_truststore(tmp_path):
    proc = _run_install_probe(stub=_stub(tmp_path), block_agent=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "install returned: False" in proc.stdout
    assert "ssl context patched: False" in proc.stdout
    assert "truststore has no inject_into_ssl" in proc.stderr


# --- the entry points -------------------------------------------------------

def test_worker_survives_a_truststore_without_inject_into_ssl(tmp_path):
    """Acceptance: the worker starts and runs; the failure is logged, not fatal."""
    proc = _run_entry(WORKER, stub=_stub(tmp_path), stdin=json.dumps(_worker_request()) + "\n")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    answer = _answer(proc)
    assert answer["id"] == 1, "the worker must answer on the protocol, not die at startup"
    assert "error" in answer or "result" in answer
    assert "no_such_operation_for_test" in answer["error"]["message"]
    # The degradation is observable, and there is no traceback to crash on.
    assert "truststore injection failed" in proc.stderr
    assert "has no attribute 'inject_into_ssl'" in proc.stderr
    assert "falling back to OpenSSL's default trust paths" in proc.stderr
    assert "Traceback" not in proc.stderr
    assert "AttributeError" not in proc.stderr


def test_worker_survives_truststore_being_absent(tmp_path):
    """Same guard, other failure mode: no importable truststore at all."""
    proc = _run_entry(WORKER, stub=_stub(tmp_path, missing=True),
                      stdin=json.dumps(_worker_request()) + "\n")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _answer(proc)["id"] == 1
    assert "truststore unavailable" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_worker_still_installs_a_healthy_truststore(tmp_path):
    """No regression: with the pinned 0.10.5 the worker installs and stays quiet."""
    proc = _run_entry(WORKER, stub=None, stdin=json.dumps(_worker_request()) + "\n")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _answer(proc)["id"] == 1
    assert proc.stderr == "", f"healthy runtime logged: {proc.stderr}"


def test_launch_survives_a_truststore_without_inject_into_ssl(tmp_path):
    """The launcher dies at the same call site before pm.cli is even imported."""
    proc = _run_entry(LAUNCH, stub=_stub(tmp_path), stdin="", args=("--help",))

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "usage" in proc.stdout.lower()
    assert "truststore injection failed" in proc.stderr
    assert "has no attribute 'inject_into_ssl'" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_launch_survives_a_non_callable_inject_into_ssl(tmp_path):
    """The API can also be present but unusable; that must not abort the CLI."""
    proc = _run_entry(LAUNCH, stub=_stub(tmp_path, not_callable=True), stdin="",
                      args=("--help",))

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "usage" in proc.stdout.lower()
    assert "truststore injection failed" in proc.stderr
    assert "Traceback" not in proc.stderr


@pytest.mark.parametrize("exc_type", ["RuntimeError", "OSError", "ValueError"])
def test_worker_survives_injection_raising_at_runtime(tmp_path, exc_type):
    """A failing callable at startup must still serve: log, degrade, answer."""
    proc = _run_entry(WORKER, stub=_stub(tmp_path, raises=exc_type),
                      stdin=json.dumps(_worker_request()) + "\n")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    answer = _answer(proc)
    assert answer["id"] == 1, "the worker must answer on the protocol, not die at startup"
    assert "no_such_operation_for_test" in answer["error"]["message"]
    assert "truststore injection failed" in proc.stderr
    assert "simulated injection failure" in proc.stderr
    assert "Traceback" not in proc.stderr
    assert "AttributeError" not in proc.stderr


@pytest.mark.parametrize("exc_type", ["RuntimeError", "OSError", "ValueError"])
def test_launch_survives_injection_raising_at_runtime(tmp_path, exc_type):
    """Same failure through the launcher: it must still print usage and exit 0."""
    proc = _run_entry(LAUNCH, stub=_stub(tmp_path, raises=exc_type),
                      stdin="", args=("--help",))

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "usage" in proc.stdout.lower()
    assert "truststore injection failed" in proc.stderr
    assert "simulated injection failure" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_launch_still_installs_a_healthy_truststore():
    """The launcher's happy path is unchanged: no warning, CLI still answers.

    Silence is the success signal here: any failed install logs a warning, so a
    clean stderr proves the injection ran rather than was skipped. (The stub's
    fake SSLContext is not a usable context for this entry point, which builds
    one at import, so the healthy launcher check uses the real truststore.)
    """
    proc = _run_entry(LAUNCH, stub=None, stdin="", args=("--help",))

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "usage" in proc.stdout.lower()
    assert proc.stderr == "", f"healthy runtime logged: {proc.stderr}"


# --- shapes the first pass did not cover -------------------------------------
# A truststore build can be invalid in ways that are not "no API": the module
# can fail while importing (truncated wheel, broken extension) or expose an
# inject_into_ssl with the wrong signature. Both used to escape the guard and
# take the entry point down before it read a single request.

def test_install_degrades_when_the_truststore_package_is_broken_at_import(tmp_path):
    """An import-time failure that is not ImportError is still 'no usable truststore'."""
    proc = _run_install_probe(stub=_stub(tmp_path, broken_import=True))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "install returned: False" in proc.stdout
    assert "ssl context patched: False" in proc.stdout
    assert "truststore unavailable or unusable" in proc.stderr
    assert "broken build: not importable at all" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_install_degrades_when_inject_into_ssl_has_the_wrong_signature(tmp_path):
    """Callable but not the API this runtime calls is an invalid truststore."""
    proc = _run_install_probe(stub=_stub(tmp_path, bad_signature=True))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "install returned: False" in proc.stdout
    assert "ssl context patched: False" in proc.stdout
    assert "truststore injection failed" in proc.stderr
    assert "missing 1 required positional argument" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_worker_survives_a_truststore_package_that_raises_at_import(tmp_path):
    """Acceptance: the worker starts and runs; the broken build is logged, not fatal."""
    proc = _run_entry(WORKER, stub=_stub(tmp_path, broken_import=True),
                      stdin=json.dumps(_worker_request()) + "\n")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    answer = _answer(proc)
    assert answer["id"] == 1, "the worker must answer on the protocol, not die at startup"
    assert "no_such_operation_for_test" in answer["error"]["message"]
    assert "truststore unavailable or unusable" in proc.stderr
    assert "broken build: not importable at all" in proc.stderr
    assert "Traceback" not in proc.stderr
    assert "RuntimeError" not in proc.stderr


def test_launch_survives_a_truststore_package_that_raises_at_import(tmp_path):
    """The launcher must survive the same invalid build before it parses arguments."""
    proc = _run_entry(LAUNCH, stub=_stub(tmp_path, broken_import=True),
                      stdin="", args=("--help",))

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "usage" in proc.stdout.lower()
    assert "truststore unavailable or unusable" in proc.stderr
    assert "broken build: not importable at all" in proc.stderr
    assert "Traceback" not in proc.stderr
    assert "RuntimeError" not in proc.stderr


def test_launch_survives_truststore_being_entirely_absent(tmp_path):
    """No truststore package at all — not just a missing attribute — must not crash.

    The package is removed from the import system, so the launcher sees the
    genuine "No module named 'truststore'" and the guard's fallback rather than
    an attribute mismatch on a present build.
    """
    proc = _run_entry(LAUNCH, stub=_truststore_absent_blocker(tmp_path),
                      stdin="", args=("--help",))

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "usage" in proc.stdout.lower()
    assert "truststore unavailable or unusable" in proc.stderr
    assert "No module named 'truststore'" in proc.stderr
    assert "Traceback" not in proc.stderr
    assert "AttributeError" not in proc.stderr


def test_worker_survives_a_non_callable_inject_into_ssl(tmp_path):
    """An API that exists but is not callable is still an injection failure."""
    proc = _run_entry(WORKER, stub=_stub(tmp_path, not_callable=True),
                      stdin=json.dumps(_worker_request()) + "\n")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    answer = _answer(proc)
    assert answer["id"] == 1, "the worker must answer on the protocol, not die at startup"
    assert "no_such_operation_for_test" in answer["error"]["message"]
    assert "truststore injection failed" in proc.stderr
    assert "not callable" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_worker_survives_a_misbuilt_inject_into_ssl_signature(tmp_path):
    """An API with the wrong signature is as unusable as a missing one."""
    proc = _run_entry(WORKER, stub=_stub(tmp_path, bad_signature=True),
                      stdin=json.dumps(_worker_request()) + "\n")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    answer = _answer(proc)
    assert answer["id"] == 1, "the worker must answer on the protocol, not die at startup"
    assert "truststore injection failed" in proc.stderr
    assert "missing 1 required positional argument" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_worker_serves_repeated_requests_after_degraded_injection(tmp_path):
    """Acceptance: a degraded startup is not fatal — the worker keeps serving."""
    answers, code, stderr = _run_worker_requests(_stub(tmp_path), count=3)

    assert code == 0, stderr
    assert [answer["id"] for answer in answers] == [1, 2, 3]
    for answer in answers:
        assert "error" in answer
        assert "no_such_operation_for_test" in answer["error"]["message"]
    # The degradation is reported once, at startup, and there is no crash.
    assert stderr.count("truststore injection failed") == 1
    assert "Traceback" not in stderr
    assert "AttributeError" not in stderr


def test_worker_installs_a_healthy_truststore_and_keeps_serving(tmp_path):
    """The success path is observable in the worker: the injection really ran."""
    marker = tmp_path / "worker-injected"
    answers, code, stderr = _run_worker_requests(
        _stub(tmp_path, inject=True, marker=marker), count=2)

    assert marker.exists(), "the worker must run the successful injection, not skip it"
    assert code == 0, stderr
    assert [answer["id"] for answer in answers] == [1, 2]
    assert stderr == "", f"healthy runtime logged: {stderr}"


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl CLI not available")
def test_degraded_install_keeps_verification_enabled(tmp_path):
    """Acceptance: falling back must not weaken verification.

    With a truststore that has no inject_into_ssl the process keeps using
    OpenSSL's default trust paths. A default context must still require
    verification, and a self-signed server must still be rejected — skipping
    injection must not turn certificate checks off.
    """
    stub = _stub(tmp_path)
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(key), "-out", str(cert), "-days", "1",
         "-subj", "/CN=localhost"],
        check=True, capture_output=True, timeout=60,
    )
    probe = """
import os
import socket
import ssl
import sys
import threading

from pm.ssl_trust import install

assert install() is False, "stub should degrade"

ctx = ssl.create_default_context()
assert ctx.verify_mode == ssl.CERT_REQUIRED, ctx.verify_mode
assert ctx.check_hostname is True

server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
server_ctx.load_cert_chain(os.environ["CERT"], os.environ["KEY"])
server = socket.socket()
server.bind(("127.0.0.1", 0))
server.listen(1)
port = server.getsockname()[1]


def serve():
    try:
        conn, _ = server.accept()
        with server_ctx.wrap_socket(conn, server_side=True):
            conn.recv(1024)
            conn.close()
    except Exception:
        pass


threading.Thread(target=serve, daemon=True).start()

try:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        with ctx.wrap_socket(raw, server_hostname="localhost"):
            pass
except ssl.SSLCertVerificationError:
    print("REJECTED")
else:
    print("ACCEPTED")
    sys.exit(1)
"""
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        capture_output=True, text=True, timeout=60, check=False,
        cwd=REPO,
        env={**_child_env(stub), "CERT": str(cert), "KEY": str(key)},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "REJECTED" in proc.stdout
    assert "Traceback" not in proc.stderr
