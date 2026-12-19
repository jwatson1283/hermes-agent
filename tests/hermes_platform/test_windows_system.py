r"""``system_tool`` relative subpaths: OpenSSH lives in <system directory>\OpenSSH\.

The OpenSSH client is not at the top level of the system directory, so the helper
must join relative subpaths and normalise the filename — and still hand back a path
for a file that isn't there instead of falling back to a search.
"""

from __future__ import annotations

import ntpath
import os

import pytest

from hermes_platform.resolver.windows_system import system_tool


@pytest.fixture
def system_directory(monkeypatch, tmp_path):
    """The ``GetSystemDirectoryW`` seam: a tmp tree standing in for the real one."""
    directory = tmp_path / "System32"
    directory.mkdir()
    monkeypatch.setattr(
        "hermes_platform.resolver.windows_system._system_directory",
        lambda: str(directory),
    )
    return directory


@pytest.mark.platforms("windows")
def test_relative_subpath_joins_the_system_directory(system_directory):
    assert system_tool("OpenSSH/ssh.exe") == ntpath.join(
        str(system_directory), "OpenSSH", "ssh.exe"
    )


@pytest.mark.platforms("windows")
def test_subpath_normalises_separators_and_filename_case(system_directory):
    assert system_tool("OpenSSH\\SSH.EXE") == ntpath.join(
        str(system_directory), "OpenSSH", "ssh.exe"
    )


@pytest.mark.platforms("windows")
def test_missing_subpath_is_returned_not_searched(system_directory):
    missing = ntpath.join(str(system_directory), "OpenSSH", "scp.exe")
    assert system_tool("OpenSSH/scp.exe") == missing
    assert not os.path.isfile(missing)


@pytest.mark.platforms("windows")
def test_top_level_tool_still_works(system_directory):
    assert system_tool("whoami.exe") == ntpath.join(str(system_directory), "whoami.exe")


@pytest.mark.platforms("posix")
def test_off_windows_returns_the_relative_name_unchanged():
    # POSIX exec never searches the cwd, so the relative name is the tool name.
    assert system_tool("OpenSSH/ssh.exe") == "OpenSSH/ssh.exe"