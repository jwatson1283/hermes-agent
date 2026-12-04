"""Effect ledger: actions a workspace rewind cannot undo.

The ledger is intentionally conservative. If a command might have changed
state outside the protected workspace, it is recorded and flagged.

Commands are analysed per *segment* (split on shell operators), not as one
blob of text. That distinction matters in both directions:

* a false negative hides damage — ``rm -rf /etc`` must not read as "reversible";
* a false positive blocks the product's headline action — ``git log --grep mail``
  must not read as "sent an email".

Bare-token matching cannot tell those apart, so the command name is taken from
the segment's argv[0] and the operands are resolved against the workspace.
"""

from __future__ import annotations

import re
from pathlib import Path

IRREVERSIBLE_PATTERNS: list[tuple[str, str, str]] = [
    (r"\bgit\s+push\b", "git_push", "Pushed commits or tags to a remote."),
    (r"\bgh\s+pr\s+create\b", "github_pr", "Opened a pull request."),
    (r"\bgh\s+release\s+create\b", "github_release", "Published a release."),
    (r"\bnpm\s+publish\b", "npm_publish", "Published an npm package."),
    (r"\byarn\s+publish\b", "npm_publish", "Published an npm package."),
    (r"\bpnpm\s+publish\b", "npm_publish", "Published an npm package."),
    (r"\bdocker\s+push\b", "docker_push", "Pushed an image to a registry."),
    (r"\bkubectl\s+(apply|delete|patch|replace)\b", "kubectl_write", "Changed a Kubernetes cluster."),
    (r"\bterraform\s+apply\b", "terraform_apply", "Applied infrastructure changes."),
    (r"\baws\s+\S+\s+(create|delete|update|put|terminate)\b", "aws_write", "Changed AWS resources."),
    (r"\bgcloud\s+\S+\s+(create|delete|update|deploy)\b", "gcloud_write", "Changed GCP resources."),
    (r"\baz\s+\S+\s+(create|delete|update)\b", "azure_write", "Changed Azure resources."),
    (r"\bcurl\b[^\n]*(-X\s*(POST|PUT|PATCH|DELETE)|--data|--upload-file)", "http_write", "Sent an HTTP write request."),
    (r"\bwget\b[^\n]*(--post-data|--post-file)", "http_write", "Sent an HTTP write request."),
    (r"\b(psql|mysql|sqlite3)\b[^\n]*\b(drop|truncate|delete|update|insert)\b", "database_write", "Changed a database."),
    (r"\bgit\s+reset\s+--hard\b", "git_reset", "Discarded uncommitted changes."),
    (r"\bgit\s+clean\s+-[a-z]*f", "git_clean", "Deleted untracked files."),
    (r"\bssh\b[^\n]+\s+['\"]?[^\n]*(rm|systemctl|docker|kubectl)\b", "remote_shell", "Ran a command on a remote host."),
]

# Command names are matched against argv[0], never as substrings of the whole
# command line, so `ls ~/mail` and `grep mail notes.txt` are not emails.
EMAIL_COMMANDS = {"sendmail", "mail", "mailx", "mutt", "msmtp", "swaks"}
DELETE_COMMANDS = {"rm", "shred", "unlink", "rmdir", "truncate"}

# Destruction that a restore genuinely undoes, because it is confined to the
# workspace and the checkpoint holds the pre-destruction contents.
LOCAL_DESTRUCTIVE_KINDS = {"git_reset", "git_clean"}

TERMINAL_TOOLS = {
    "terminal",
    "shell",
    "bash",
    "run_command",
    "execute_command",
    "exec",
    "local_terminal",
}

PATH_KEYS = ("path", "file_path", "filename", "target")

# `cmd1 && cmd2 | cmd3; cmd4` -> four independent command segments.
_SEGMENT_SPLIT_RE = re.compile(r"\|\||&&|[;|\n]|&(?![>&])")
# Wrappers whose own tokens are not the command being run.
_PREFIX_COMMANDS = {"sudo", "doas", "env", "nohup", "time", "command", "builtin", "exec", "nice"}


def _command_from(args: dict) -> str:
    for key in ("command", "cmd", "script"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _segments(command: str) -> list[list[str]]:
    """Split a shell command line into argv lists, stripping harmless prefixes."""
    segments: list[list[str]] = []
    for raw in _SEGMENT_SPLIT_RE.split(command):
        tokens = raw.strip().split()
        while tokens:
            head = tokens[0]
            if head in _PREFIX_COMMANDS:
                tokens.pop(0)
                continue
            # `FOO=bar` assignment prefix (env-style).
            if "=" in head and not head.startswith("-") and head.split("=", 1)[0].isidentifier():
                tokens.pop(0)
                continue
            break
        if tokens:
            segments.append(tokens)
    return segments


def _command_name(token: str) -> str:
    return re.split(r"[\\/]", token)[-1].lower()


def _resolve_target(value: str, workspace: Path | None) -> tuple[Path | None, bool]:
    """Resolve an operand against the workspace.

    Returns ``(path, knowable)``. ``knowable`` is False when the operand depends
    on shell expansion we cannot evaluate (``$HOME``, ``*`` in the middle of a
    path, command substitution) — those are treated as outside the workspace,
    because guessing that an unexpanded token is "somewhere safe" is how a
    ledger starts lying.
    """
    if "$" in value or "`" in value or "$(" in value:
        return None, False
    try:
        candidate = Path(value).expanduser()
    except (RuntimeError, KeyError):
        return None, False
    if "~" in value and not candidate.is_absolute():
        # expanduser refused an unknown user such as ~svc
        return None, False
    if not candidate.is_absolute():
        candidate = (workspace or Path.cwd()) / candidate
    try:
        return candidate.resolve(), True
    except OSError:
        return None, False


def _inside_workspace(value: str, workspace: Path | None) -> bool:
    resolved, knowable = _resolve_target(value, workspace)
    if not knowable or resolved is None or not workspace:
        return False
    root = workspace.resolve()
    return resolved == root or root in resolved.parents


def _outside_workspace(value: str, workspace: Path | None) -> bool:
    """True only when we can prove the path lands outside the workspace."""
    resolved, knowable = _resolve_target(value, workspace)
    if not knowable or resolved is None or not workspace:
        return False
    root = workspace.resolve()
    return not (resolved == root or root in resolved.parents)


def _operands(tokens: list[str]) -> list[str]:
    """Non-flag operands, honouring `--` as end-of-flags."""
    out: list[str] = []
    seen_dashdash = False
    for token in tokens[1:]:
        if not seen_dashdash:
            if token == "--":
                seen_dashdash = True
                continue
            if token.startswith("-"):
                continue
        out.append(token)
    return out


def _delete_effects(tokens: list[str], workspace: Path | None) -> list[dict]:
    """A delete is reversible only if every operand is inside the workspace."""
    operands = _operands(tokens)
    if not operands:
        return []
    outside = [value for value in operands if not _inside_workspace(value, workspace)]
    if not outside:
        return [
            {
                "kind": "workspace_delete",
                "reversible": True,
                "reason": "Deleted files inside the workspace.",
                "evidence": " ".join(tokens)[:300],
            }
        ]
    return [
        {
            "kind": "outside_workspace_delete",
            "reversible": False,
            "reason": "Deleted files outside the protected workspace, where no checkpoint exists.",
            "evidence": " ".join(tokens)[:300],
        }
    ]


def _terminal_effects(command: str, workspace: Path | None) -> list[dict]:
    effects: list[dict] = []
    seen: set[str] = set()

    for tokens in _segments(command):
        name = _command_name(tokens[0])
        evidence = " ".join(tokens)[:300]

        if name in EMAIL_COMMANDS:
            if "email" not in seen:
                seen.add("email")
                effects.append(
                    {
                        "kind": "email",
                        "reversible": False,
                        "reason": "Sent an email.",
                        "evidence": evidence,
                    }
                )
            continue

        if name in DELETE_COMMANDS:
            for effect in _delete_effects(tokens, workspace):
                if effect["kind"] in seen:
                    continue
                seen.add(effect["kind"])
                effects.append(effect)
            continue

        text = " ".join(tokens)
        for pattern, kind, reason in IRREVERSIBLE_PATTERNS:
            if kind in seen:
                continue
            if re.search(pattern, text, re.IGNORECASE):
                seen.add(kind)
                effects.append(
                    {
                        "kind": kind,
                        "reversible": kind in LOCAL_DESTRUCTIVE_KINDS,
                        "reason": reason,
                        "evidence": evidence,
                    }
                )
    return effects


def classify(tool_name: str, args: dict, workspace: Path | None = None) -> list[dict]:
    """Return the effects a completed tool call may have produced."""
    effects: list[dict] = []

    command = _command_from(args)
    if command:
        effects.extend(_terminal_effects(command, workspace))

    if tool_name not in TERMINAL_TOOLS:
        for key in PATH_KEYS:
            value = args.get(key)
            if isinstance(value, str) and _outside_workspace(value, workspace):
                effects.append(
                    {
                        "kind": "outside_workspace_write",
                        "reversible": False,
                        "reason": "Wrote outside the protected workspace, where no checkpoint exists.",
                        "evidence": value,
                    }
                )
                break

    return effects
