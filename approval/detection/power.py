"""Host power-state (reboot/shutdown) hardline rules and their opt-in tables.

Split out of :mod:`approval.detection.patterns` so the power-state rules live in one topical
module. Pure data and regex fragments: no config reads (the opt-in READER lives in
:mod:`approval.context` and reads only the root-owned managed config).

The four verbs that used to share one description (``system shutdown/reboot``) are split by
category here: an operator may opt ONE category out of the unconditional floor with
``approvals.allow_reboot`` / ``approvals.allow_shutdown`` in the root-owned
``/etc/hermes/config.yaml``. An opted-in command is NOT auto-run: the gate in
:mod:`approval.gate` still requires a live human approval every time (or, with the second
``<cat>_without_approval`` key also on, no prompt in interactive sessions). A command that
could plausibly do either thing (``shutdown -r -h``, ``reboot -p``, ``poweroff --reboot``)
matches BOTH categories, so it stays blocked unless both are enabled — classification
ambiguity never widens the opt-in.
"""

# `shutdown` reboots only with -r/--reboot; -h/-H/-P/--halt/--poweroff (or no flag) halt the host.
# Variants are fully lowercased before matching, so -[a-z]*[hp] also covers -H/-P. Real ;/&/|
# separators are already newlines in the detection variants, so [^\n]* scans only this
# command's arguments. In the budget fallback (raw text) [^\n]* can cross a separator on the
# same line: that only ever ADDS a category, i.e. blocks more, never less.
_SHUTDOWN_REBOOT_FLAG = r'(?=[^\n]*\s(?:-[a-z]*r[a-z]*|--reboot)\b)'
_SHUTDOWN_HALT_FLAG = r'(?=[^\n]*\s(?:-[a-z]*[hp][a-z]*|--halt|--poweroff)\b)'

_REBOOT_DESC = "system reboot"
_REBOOT_INIT_DESC = "init/telinit 6 (reboot)"
_REBOOT_SYSTEMCTL_DESC = "systemctl reboot/kexec"
_SHUTDOWN_DESC = "system shutdown/poweroff/halt"
_SHUTDOWN_INIT_DESC = "init/telinit 0 (shutdown)"
_SHUTDOWN_SYSTEMCTL_DESC = "systemctl poweroff/halt (shutdown)"

# Hardline descriptions an operator may opt out of the floor, keyed to their category. An
# opted-in category is NOT auto-run: it goes to the human-only power gate in approval.gate
# (which reuses the SMART_MANUAL_ONLY_DESCRIPTIONS one-shot route) — smart mode, allowlists,
# session approvals, yolo/off and unattended approve modes cannot approve it.
HARDLINE_OPT_IN_CATEGORIES = {
    _REBOOT_DESC: "reboot", _REBOOT_INIT_DESC: "reboot", _REBOOT_SYSTEMCTL_DESC: "reboot",
    _SHUTDOWN_DESC: "shutdown", _SHUTDOWN_INIT_DESC: "shutdown",
    _SHUTDOWN_SYSTEMCTL_DESC: "shutdown",
}
# config.yaml key (under ``approvals``) that opts each category out of the hardline floor.
HARDLINE_OPT_IN_SETTINGS = {"reboot": "approvals.allow_reboot", "shutdown": "approvals.allow_shutdown"}
# Second, separate level per category: with BOTH approvals.allow_<cat> and
# approvals.<cat>_without_approval true, an interactive session runs that category without a
# prompt. The without_approval key alone has no effect (the category stays on the hardline
# floor), and contexts with nobody to ask (cron, -q, unattended platforms) still deny.
HARDLINE_NO_APPROVAL_SETTINGS = {
    "reboot": "approvals.reboot_without_approval",
    "shutdown": "approvals.shutdown_without_approval",
}
# Any of the four keys above, as a whole word (bare or ``approvals.``-prefixed). Commands that
# write one are a hardline rule of their own in approval.detection.patterns (never opt-in).
_POWER_SETTING_KEY_RE = r'\b(?:allow_reboot|allow_shutdown|reboot_without_approval|shutdown_without_approval)\b'
_POWER_SETTING_WRITE_DESC = "agent edit of host power approval settings (approvals.allow_reboot/...)"


def hardline_opt_in_setting(description: str) -> str | None:
    """Config key that would lift this hardline block (``None`` for non-opt-in rules)."""
    category = HARDLINE_OPT_IN_CATEGORIES.get(description)
    return HARDLINE_OPT_IN_SETTINGS.get(category) if category else None


def _verb(name_re: str) -> str:
    """Command-name matcher for _CMDPOS-anchored rules: the bare verb (or the same name behind a
    directory prefix, which _CMDPOS already consumed). The HEAD guard keeps ``reboot-helper``
    and ``shutdown.sh`` out while still matching ``shutdown.exe``."""
    return rf'(?:{name_re})\b(?!-|\.(?!exe\b))'


def build_power_state_patterns(cmdpos: str) -> list:
    """The six per-category host power-state rules, anchored at *cmdpos* (the _CMDPOS fragment
    from approval.detection.patterns, which already eats sudo/env/wrapper prefixes and an
    optional directory prefix on the verb)."""
    # systemctl global flags may precede the verb (`systemctl --force reboot`, `systemctl -i poweroff`).
    systemctl_prefix = cmdpos + r'systemctl\b\s+(?:-[^\s]+\s+)*'
    return [
        # reboot category
        (cmdpos + _verb(r'reboot'), _REBOOT_DESC),
        (cmdpos + _verb(r'shutdown') + _SHUTDOWN_REBOOT_FLAG, _REBOOT_DESC),
        (cmdpos + _verb(r'(?:halt|poweroff)') + r'[^\n]*\s--reboot\b', _REBOOT_DESC),
        (cmdpos + r'(?:tel)?init\s+6\b', _REBOOT_INIT_DESC),
        (systemctl_prefix + r'(?:reboot|kexec)\b', _REBOOT_SYSTEMCTL_DESC),
        # shutdown / poweroff / halt category
        (cmdpos + _verb(r'(?:halt|poweroff)'), _SHUTDOWN_DESC),
        # Plain `shutdown` (no -r) or any shutdown carrying a halt/poweroff flag.
        (cmdpos + _verb(r'shutdown') + r'(?:(?!' + _SHUTDOWN_REBOOT_FLAG + r')|' + _SHUTDOWN_HALT_FLAG + r')',
         _SHUTDOWN_DESC),
        (cmdpos + _verb(r'reboot') + r'[^\n]*\s(?:-[a-z]*p[a-z]*|--poweroff|--halt)\b', _SHUTDOWN_DESC),
        (cmdpos + r'(?:tel)?init\s+0\b', _SHUTDOWN_INIT_DESC),
        (systemctl_prefix + r'(?:poweroff|halt)\b', _SHUTDOWN_SYSTEMCTL_DESC),
    ]


def build_power_setting_patterns(cmdpos: str, global_flags: str, hermes_config_path: str) -> list:
    """Hardline rules for an agent command that WRITES one of the four power keys: ``hermes
    config set|unset`` naming a key, or a redirect / tee / in-place edit of the user
    ``config.yaml`` in a command that names one. The keys are read only from the root-owned
    managed config, so these writes are inert today; the guard keeps the agent from flipping
    them if a future reader ever trusts the user config, and stops prompt-churn over a no-op."""
    return [
        (cmdpos + r'(?:hermes\b|python[0-9.]*\s+-m\s+hermes_cli(?:\.main)?)'
         r'\s+' + global_flags + r'config\s+(?:set|unset)\b[^\n]*' + _POWER_SETTING_KEY_RE,
         _POWER_SETTING_WRITE_DESC),
        (r'(?:^|\n)(?=[^\n]*' + _POWER_SETTING_KEY_RE + r')[^\n]*(?:>|\btee\b|\bsed\s+(?:-[^\s]*i|--in-place)|'
         r'\b(?:perl|ruby|yq)\b[^\n]*\s-[^\s]*i)[^\n]*' + hermes_config_path,
         _POWER_SETTING_WRITE_DESC),
    ]
