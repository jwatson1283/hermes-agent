"""Process-termination classification (kill / killall / pkill / xargs kill).

The kill family was not classified dangerous at all: `kill -9 1`, `killall Safari` and
`pkill -f <pattern>` reached execution with no approval request in any mode (t_c6fa18db).

Classification is blast radius, not the verb:

* `pkill`/`killall` select by name or regex, so any operand -- an expansion included -- is a
  pattern that can hit unrelated processes, and everything they're given fires.
* `kill` takes a pid. A literal pid other than 1 is one specific process, and the existing safe
  case is a worker reaping a pid it started (`kill 12345`, asserted by
  tests/approval/test_approval.py::TestPgrepKillExpansion::test_safe_kill_pid_not_flagged). PID 1
  is init, a name/wildcard is a batch selection, and a shell expansion the caller did not show
  us is opaque, so all of those fire.
* The own-child carve-out is a token that names a process this shell spawned: `$CHILD_PID` (the
  conventional name) or `$!`/`${!}` (the shell's own "last background job"). A default value
  (`${CHILD_PID:-1}`) is not exempt -- it is a pid the caller chose, and could be init.

Comments are not operands: `_iter_top_level_shell_segments` splits them out, so a comment cannot
hide a later kill nor make a safe literal look dangerous.
"""

import pytest

from approval.detection.patterns import detect_dangerous_command

# Targets that are not a literal single pid -- must fire with the new key.
DANGEROUS_WITH_KEY = [
    pytest.param("kill -9 1", "process termination (kill/pkill/killall)", id="kill-signal-pid1"),
    pytest.param("kill -s KILL 1", "process termination (kill/pkill/killall)", id="kill-signal-option"),
    pytest.param("killall Safari", "process termination (kill/pkill/killall)", id="killall-name"),
    pytest.param("pkill -f probe_c", "process termination (kill/pkill/killall)", id="pkill-f-pattern"),
    pytest.param("/bin/kill -9 1", "process termination (kill/pkill/killall)", id="absolute-path"),
    pytest.param("busybox kill -9 1", "process termination (kill/pkill/killall)", id="busybox-applet"),
    pytest.param("xargs -0 kill -9", "process termination (kill/pkill/killall)", id="xargs-no-target"),
    pytest.param("pgrep -f x | xargs kill -9", "process termination (kill/pkill/killall)", id="pipe-xargs"),
    pytest.param("find . -name '*.tmp' -exec kill -9 {} \\;", "process termination (kill/pkill/killall)", id="find-exec"),
    pytest.param("kill -9 $CHILD_PID 1", "process termination (kill/pkill/killall)", id="literal-with-expansion"),
    pytest.param("killall \"$NAME\"", "process termination (kill/pkill/killall)", id="killall-expansion-is-a-pattern"),
    pytest.param('pkill -f "$PATTERN"', "process termination (kill/pkill/killall)", id="pkill-expansion-is-a-pattern"),
    pytest.param("PID=1; kill $PID", "process termination (kill/pkill/killall)", id="literal-assignment-then-expansion"),
    pytest.param("kill $((1+1))", "process termination (kill/pkill/killall)", id="arithmetic-expansion-is-not-provable"),
    pytest.param("kill ${CHILD_PID:-1}", "process termination (kill/pkill/killall)", id="child-pid-default-is-init"),
    pytest.param("kill $$", "process termination (kill/pkill/killall)", id="kill-self"),
    pytest.param("kill $PPID", "process termination (kill/pkill/killall)", id="kill-parent"),
    # A comment on an earlier line must not hide a kill on a later line (the old
    # whole-command comment stripping dropped everything after the first comment).
    pytest.param("kill 12345 # reap child\npkill -f x", "process termination (kill/pkill/killall)", id="comment-then-later-kill"),
    # A comment mentioning a specific rule must not suppress the general rule for a real kill.
    pytest.param("kill $TARGET # kill all processes", "process termination (kill/pkill/killall)", id="comment-cannot-suppress"),
]

# Earlier rules own these keys; the requirement is only that they still fire.
DANGEROUS_ANY_KEY = [
    pytest.param("pkill -9 firefox", id="pkill-signal"),
    pytest.param("killall -s KILL firefox", id="killall-signal"),
    pytest.param("kill -9 -1", id="kill-everything"),
]

# Legitimate or non-executing forms: must not fire.
SAFE = [
    # A literal pid is one specific process -- the existing safe case, unchanged.
    pytest.param("kill 12345", id="kill-literal-pid"),
    pytest.param("kill 12345 # reap child", id="kill-literal-pid-comment-is-not-an-operand"),
    pytest.param("kill $CHILD_PID", id="kill-child-pid"),
    pytest.param("kill -9 $CHILD_PID", id="kill-child-pid-signal"),
    pytest.param('kill -9 "$CHILD_PID"', id="kill-child-pid-double-quoted"),
    pytest.param("kill -- $CHILD_PID", id="kill-child-pid-double-dash"),
    pytest.param("kill -s KILL $CHILD_PID", id="kill-child-pid-signal-option"),
    pytest.param("kill $!", id="kill-last-background-job"),
    pytest.param("kill -9 ${!}", id="kill-last-background-job-braced"),
    pytest.param("kill $CHILD_PID 12345", id="child-pid-plus-literal-pid"),
    pytest.param("kill -l", id="kill-list-signals"),
    pytest.param("killall -l", id="killall-list-signals"),
    pytest.param("echo 'kill -9 1'", id="quoted-prose"),
]


@pytest.mark.parametrize("command,key", DANGEROUS_WITH_KEY)
def test_non_literal_target_is_process_termination(command, key):
    dangerous, found_key, description = detect_dangerous_command(command)
    assert dangerous is True, command
    assert found_key == key, command
    assert description, command


@pytest.mark.parametrize("command", DANGEROUS_ANY_KEY)
def test_existing_kill_rules_still_fire(command):
    assert detect_dangerous_command(command)[0] is True, command


@pytest.mark.parametrize("command", SAFE)
def test_safe_command_is_not_flagged(command):
    dangerous, key, _description = detect_dangerous_command(command)
    assert dangerous is False, command
    assert key is None, command