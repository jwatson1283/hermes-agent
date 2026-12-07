"""Regression tests for `rm` delete-path variants (#151591).

Before the fix, only absolute-path and recursive `rm` required approval:
a leading '/' anchored the rule, so `rm *.log`, `rm ../secret.txt` and
`rm a.txt b.txt` deleted with no prompt at all. The expected gating
behaviour pinned here:

GATED (approval required — ``detect_dangerous_command`` is dangerous):
  * absolute operands (``rm /tmp/x``) and recursive deletes — pre-existing;
  * any unquoted glob operand (``*``, ``?``, ``[...]``) at command position, and
    behind any command prefix (``FOO=1``, ``sudo -u root``, ``nice -n 10``,
    ``timeout 30``, ``command``, ``env -i``) — the operand pass peels prefixes,
    so the glob rule is evaluated there, not on the raw command position;
  * any operand containing a ``..`` path segment, quoted or not, after
    ``--`` or with a backslash separator (``rm ../x``, ``rm "..\\x"``), including
    the spellings the shell decodes first: ANSI-C quoting
    (``rm $'\\x2e\\x2e/x'``), backslash escapes (``rm \\.\\./x``) and ``${IFS}``
    as a word separator (``rm${IFS}../x``);
  * more than one operand (``rm a.txt b.txt``), wherever they appear —
    mixed with flags, globs, ``..`` or absolute paths;
  * the same shapes after chaining/prefixes (``&&``, ``;``, ``||``, newline,
    ``sudo``, ``/bin/rm``, a subshell, a pipe, a redirection).

NOT GATED (no approval):
  * a single relative operand (``rm notes.txt``, ``rm -f ./notes.txt``) —
    intentional, see ``TestRmFalsePositiveFix`` in test_approval.py;
  * one quoted/escaped operand, even if it contains a space
    (``rm "a b.txt"``, ``rm a\\ b.txt``) or a literal glob character
    (``rm "*.log"`` — the shell does not expand it);
  * comments and redirection targets, which are not operands
    (``rm notes.txt # a b``, ``rm notes.txt >/dev/null 2>&1``);
  * non-delete commands that merely mention ``rm``, globs or ``..`` paths
    as data (``grep``, ``echo``, ``cat``, ``ls``, ``cp``, ``mv``,
    ``find -print``, a commit message, an inert heredoc body).

Known over-gate (fail-safe direction, documented in the fix commit):
``rm \\*.log`` prompts even though the escaped glob is literal, because the
glob rule is a quote-masked regex that cannot see the escape.
"""

import pytest

from approval.gate import detect_dangerous_command

# Descriptions double as pattern keys for every rule exercised here.
ABSOLUTE = "delete in root path"
RECURSIVE = "recursive delete"
GLOB = "delete with a glob"
DOTDOT = "delete outside the working directory through .."
MULTIPLE = "delete of multiple paths"


@pytest.mark.parametrize("command,expected_key", [
    # Absolute operands (pre-existing rule, anchored here as the baseline).
    ("rm /tmp/scratch.txt", ABSOLUTE),
    ("rm -f /tmp/scratch.txt", ABSOLUTE),
    ("rm -- /abs/path.txt", ABSOLUTE),
    # Recursive deletes (pre-existing), including flags after operands.
    ("rm -r dir", RECURSIVE),
    ("rm -rf build/", RECURSIVE),
    ("rm dir -rf", "recursive delete (flags after operands)"),
])
def test_absolute_and_recursive_deletes_require_approval(command, expected_key):
    assert detect_dangerous_command(command) == (True, expected_key, expected_key), command


@pytest.mark.parametrize("command", [
    "rm *.log",
    "rm -f *.log",
    "rm -- *.log",
    "rm file?.txt",
    "rm [abc].txt",
    "rm dir/*.txt",
    "rm ./build-*.o",
    "sudo rm *.log",
    r"rm \*.log",  # escaped glob: documented over-gate, fails safe
    # A glob after a substitution: the word reader ends the word at the first `)` of
    # `$((1+2))`, so `)*` must not fall outside the scanned span (it gated at bd3118eb9b).
    "rm $((1+2))*",
    "rm $((1+2))*.log",
    "rm $(echo x)*.log",
    "rm `echo x`*.log",
    "rm ${x}*.log",
    'rm "$PWD"/*.log',
    # extglob: the word reader ends at `(`, so the extension helper must still see the glob
    # (all of these gated at bd3118eb9b through the removed command-position rule).
    "rm -f !(*.keep)",
    "rm !(*.py|*.md)",
])
def test_glob_deletes_require_approval(command):
    assert detect_dangerous_command(command) == (True, GLOB, GLOB), command


@pytest.mark.parametrize("command", [
    # A glob makes the operand set unknowable, so the rule must survive every way a shell
    # can put `rm` behind a prefix. A regex anchored at command position only sees the
    # prefix; the operand pass peels it, so glob detection lives there.
    "FOO=1 rm *.log",
    "PATH=/tmp:$PATH rm *.log",
    "sudo -u root rm *.log",
    "nice -n 10 rm *.log",
    "timeout 30 rm *.log",
    "command rm *.log",
    "env -i rm *.log",
    "FOO=1 sudo -u root nice -n 10 rm *.log",  # stacked prefixes
])
def test_glob_deletes_behind_command_prefixes_require_approval(command):
    assert detect_dangerous_command(command) == (True, GLOB, GLOB), command


@pytest.mark.parametrize("command", [
    "rm ../secret.txt",
    "rm -f ../secret.txt",
    "rm ../../secret.txt",
    "rm ./../secret.txt",
    "rm a/../secret.txt",
    'rm "../secret.txt"',
    "rm '../secret.txt'",
    "rm -- ../secret.txt",
    r"rm ..\secret.txt",
    "rm -f ../a ../b",  # '..' outranks the multiple-operands rule
])
def test_dotdot_deletes_require_approval(command):
    assert detect_dangerous_command(command) == (True, DOTDOT, DOTDOT), command


@pytest.mark.parametrize("command,expected_key", [
    # Git Bash spells `rm` as `rm.exe`. These were gated only by the command-position regex the
    # operand pass replaced, so the walk must accept the suffix or the move is a regression.
    ("rm.exe *.log", GLOB),
    ("rm.exe ../x", DOTDOT),
    ("rm.exe a.txt b.txt", MULTIPLE),
    ("C:/Git/usr/bin/rm.exe *.log", GLOB),
])
def test_rm_exe_delete_variants_require_approval(command, expected_key):
    assert detect_dangerous_command(command) == (True, expected_key, expected_key), command


@pytest.mark.parametrize("command,expected_key", [
    # Spellings the shell decodes before `rm` sees an argv: the operand walk must read the
    # expanded text, not the source bytes, or each of these deletes silently.
    (r"rm $'\x2e\x2e/secret.txt'", DOTDOT),        # ANSI-C quoting for `../secret.txt`
    (r"rm $'\x2e\x2e'/secret.txt", DOTDOT),        # ANSI-C quote as one segment
    (r"rm \.\./secret.txt", DOTDOT),               # backslash-escaped dots
    ("rm${IFS}../x", DOTDOT),                      # IFS as the word separator
    ("rm a.txt${IFS}b.txt", MULTIPLE),             # IFS splits one word into two operands
    ("rm$IFS../x", DOTDOT),                        # bare $IFS spelling
])
def test_encoded_delete_spellings_require_approval(command, expected_key):
    assert detect_dangerous_command(command) == (True, expected_key, expected_key), command


@pytest.mark.parametrize("command", [
    "rm a.txt b.txt",
    "rm -f a.txt b.txt",
    "rm ./a.txt ./b.txt",
    "rm -- a.txt b.txt",
    "rm a.txt -- b.txt",
    'rm "a.txt" "b.txt"',
    "rm 'a.txt' 'b.txt'",
    "rm a.txt b.txt c.txt",
])
def test_multi_target_deletes_require_approval(command):
    assert detect_dangerous_command(command) == (True, MULTIPLE, MULTIPLE), command


@pytest.mark.parametrize("command,expected_key", [
    # Mixed arguments: any one gated trait gates the whole command; the key
    # is whichever rule the detector hits first.
    ("rm notes.txt *.log", MULTIPLE),
    ("rm -f *.log notes.txt", GLOB),
    ("rm *.log ../b.txt", GLOB),
    ("rm ../b.txt *.log", DOTDOT),
    ("rm a.txt ../b.txt", DOTDOT),
    ("rm ./a.txt ../b.txt", DOTDOT),
    ("rm a.txt /tmp/b.txt", MULTIPLE),
    ("rm -f notes.txt extra.txt", MULTIPLE),
    # Quoted paths: quotes do not hide '..' or a second operand.
    ('rm "a.txt" "../b.txt"', DOTDOT),
    ("rm 'a.txt' 'b.txt'", MULTIPLE),
])
def test_mixed_argument_deletes_require_approval(command, expected_key):
    assert detect_dangerous_command(command) == (True, expected_key, expected_key), command


@pytest.mark.parametrize("command,expected_key", [
    ("echo hi && rm ../secret.txt", DOTDOT),
    ("true; rm a.txt b.txt", MULTIPLE),
    ("cd sub && rm ../../secret.txt", DOTDOT),
    ("echo ok || rm a.txt b.txt", MULTIPLE),
    ("(rm ../secret.txt)", DOTDOT),
    ("/bin/rm ../secret.txt", DOTDOT),
    ("echo hi\nrm ../secret.txt", DOTDOT),
    ("rm *.log; rm notes.txt", GLOB),
    ("rm *.log | cat", GLOB),
    # A redirection hides nothing: operands before it still gate.
    ("rm ../secret.txt > /dev/null", DOTDOT),
    ("rm a.txt b.txt > /dev/null", MULTIPLE),
])
def test_chained_deletes_require_approval(command, expected_key):
    assert detect_dangerous_command(command) == (True, expected_key, expected_key), command


@pytest.mark.parametrize("command", [
    # Single-file relative deletes stay allowed (TestRmFalsePositiveFix).
    "rm notes.txt",
    "rm -f notes.txt",
    "rm ./notes.txt",
    "rm readme.txt",
    "rm run.sh",
    "rm -v notes.txt",
    "rm -f -- notes.txt",
    "rm -- -f",
    # One quoted/escaped operand is one operand, spaces and all; a quoted
    # glob is a literal filename the shell never expands.
    'rm "a b.txt"',
    "rm 'a b.txt'",
    r"rm a\ b.txt",
    'rm "a.txt b.txt"',
    'rm "*.log"',
    # Comments and redirection targets are not operands.
    "rm notes.txt # cleanup a b",
    "rm a.txt # b.txt c.txt",
    "rm notes.txt > /dev/null",
    "rm notes.txt >/dev/null 2>&1",
    # Benign chaining around an allowed single-file delete.
    "rm notes.txt && echo done",
    "echo done && rm notes.txt",
    "rm notes.txt; echo done",
])
def test_single_relative_deletes_stay_unprompted(command):
    assert detect_dangerous_command(command) == (False, None, None), command


@pytest.mark.parametrize("command", [
    # Non-delete commands mentioning rm/globs/'..' as data stay quiet.
    "cat ../notes.txt",
    "ls *.log",
    "ls ../",
    "cat a.txt b.txt",
    "grep -r 'rm *.log' .",
    "grep ../secret.txt notes.txt",
    'git commit -m "rm *.log cleanup notes"',
    'echo "rm ../secret.txt"',
    "echo *.log",
    "echo rm a.txt b.txt",
    "cp a.txt b.txt",
    "cp ../a.txt ./b.txt",
    "mv a.txt b.txt",
    "find . -name '*.tmp' -print",
    "printf '%s' 'rm ../x'",
    # An inert (quoted-delimiter) heredoc body is prose, not a command.
    "cat <<'EOF'\nrm ../secret.txt\nEOF",
])
def test_non_delete_commands_stay_unprompted(command):
    assert detect_dangerous_command(command) == (False, None, None), command


def test_gated_variants_blocked_end_to_end(monkeypatch):
    """The detector verdict above is what the guard enforces: in unattended
    (cron deny) mode a gated delete variant is refused, a safe command runs."""
    from unittest.mock import patch

    from approval.gate import check_all_command_guards

    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    monkeypatch.delenv("HERMES_INTERACTIVE", raising=False)
    monkeypatch.delenv("HERMES_GATEWAY_SESSION", raising=False)
    monkeypatch.delenv("HERMES_YOLO_MODE", raising=False)
    with patch("approval.context._get_cron_approval_mode", return_value="deny"):
        for command in ("rm *.log", "rm ../secret.txt", "rm a.txt b.txt",
                        "sudo -u root rm *.log", "FOO=1 rm *.log",
                        r"rm $'\x2e\x2e/secret.txt'"):
            assert check_all_command_guards(command, "local")["approved"] is False, command
        assert check_all_command_guards("rm notes.txt", "local")["approved"] is True
        assert check_all_command_guards("cat ../notes.txt", "local")["approved"] is True
