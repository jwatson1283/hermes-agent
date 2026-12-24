# Sourced, never executed: how a POSIX shell gets the Hermes dev environment.
# `activate` (interactive, reversible) and `scripts/run-in-hermes-env` (a child
# process, one-way) both build on it; neither owns any of it.
#
#   hermes_sync REPO [FLAG]         bring the install up to date (setup-hermes.sh)
#   hermes_compose_env REPO DIALECT print the composed environment, `sh` or `fish`
#   hermes_apply_env SCRIPT         evaluate a composed `sh` script into this shell
#   hermes_activation_current REPO  is the inherited environment still REPO's?
#   hermes_ensure_env REPO          sync, compose and apply unless it is current
#
# pm records, beside the installed-state file named by __HERMES_ACTIVATED, one
# stamp per dependency input carrying the exact mtime that input had when the
# install was last verified against it (pm.environments.record_activation_inputs).
# Any input whose mtime DIFFERS from its stamp (newer or older, since a branch
# switch can move it either way) means the inherited environment may not match
# its inputs. `-nt`/`-ot` are bash builtins, so the check costs no process
# spawn, and every successful sync re-records, so one re-sync settles it.
# Missing stamps or inputs, a dangling sentinel or a literal "1" all read as
# stale, and so does an install that did not build the test environment:
# every environment this library composes includes it.

# hermes_worktree_install_pending REPO: 0 when setup-hermes.sh would build a
# fresh install for REPO, 1 when it already has one (or REPO is not a linked
# worktree). A linked worktree has its own install key -- the sha256 of its
# path -- so it can never share the main checkout's install; on a nearly full
# disk that cost is invisible from `source ./activate`. The probe goes through
# pm.environments.install_state_dir, the same key setup uses, so it cannot
# drift from the install it predicts.
hermes_worktree_install_pending() {
    local repo="$1" gitdir state python
    [ -f "$repo/.git" ] || return 1
    gitdir="$(git -C "$repo" rev-parse --git-dir 2>/dev/null)" || return 1
    case "$gitdir" in */worktrees/*) ;; *) return 1 ;; esac
    hermes_activation_current "$repo" && return 1
    python="$(hermes_bootstrap_python "$repo")" || return 0
    state="$(PYTHONPATH="$repo" "$python" -c '
import sys
from pathlib import Path
from pm.environments import install_state_dir
print(install_state_dir(Path(sys.argv[1])))
' "$repo" 2>/dev/null)" || return 0
    [ -n "$state" ] && [ -d "$state" ] && return 1
    return 0
}

# hermes_warn_worktree_install REPO: say so before setup spends ~1 GB on a
# linked worktree that has no install yet. Stated up front instead of silent.
hermes_warn_worktree_install() {
    hermes_worktree_install_pending "$1" || return 0
    printf '%s\n' "warning: $1 is a linked git worktree with no tool install yet; setup-hermes.sh will build a separate install for it (~1 GB, several minutes) instead of sharing the main checkout's. Check free space first." >&2
}

# hermes_sync REPO [--test-environment[=EXTRAS]]: run setup in a child, so a
# failure cannot exit or half-change the caller's shell and setup never
# republishes launchers or shell config. Progress goes to stderr.
hermes_sync() {
    local repo="$1" test_environment="${2:---test-environment}"
    hermes_warn_worktree_install "$repo"
    (
        unset PYTHONHOME PYTHONPATH VIRTUAL_ENV
        bash "$repo/setup-hermes.sh" --runtime-only "$test_environment"
    ) >&2
}

# hermes_data_root HERMES_HOME: the data root a home belongs to.
# Mirrors hermes_constants._hermes_root_of (the rule pm.environments.store_root
# applies): a home under the native root is that root, and <root>/profiles/<name>
# folds back to <root>; anything else is its own root. The shell cannot call
# Python here, so this is the same rule re-expressed -- structural, not a regex
# over the path shape. _is_hermes_profiles_root / _HERMES_HOME_MARKERS are a
# stricter *profile detection* layer used elsewhere; get_default_hermes_root does
# not consult them, so the store fold stays structural too.
hermes_data_root() {
    local home="${1:-}" native="${HOME}/.hermes" parent name
    [ -n "$home" ] || { printf '%s\n' "$native"; return 0; }
    case "$home" in
        "$native"/*)
            # Under the native root (default home, or a profile of it): the root.
            printf '%s\n' "$native"
            return 0
            ;;
    esac
    # <root>/profiles/<name> -- the only suffix pm folds. Parameter expansion,
    # not dirname/basename: this runs on every bootstrap and forks nothing.
    parent=${home%/*}
    [ "$parent" = "$home" ] && parent=""
    name=${parent##*/}
    if [ -n "$parent" ] && [ "$name" = "profiles" ]; then
        printf '%s\n' "${parent%/*}"
        return 0
    fi
    printf '%s\n' "$home"
}

# hermes_bootstrap_python REPO: print the interpreter that can run pm before
# any dependency is importable. It only emits the environment; it installs nothing.
hermes_bootstrap_python() {
    local repo="$1" store candidate root
    for candidate in "$repo/.venv/bin/python" "$repo/.venv/Scripts/python.exe" \
                     "$repo/venv/bin/python" "$repo/venv/Scripts/python.exe"; do
        [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
    done
    root=$(hermes_data_root "${HERMES_HOME:-}")
    for store in "${HERMES_RUNTIME_DIR:-}" "$repo/../tools" "$root/tools"; do
        [ -n "$store" ] || continue
        for candidate in "$store"/python-*/bin/python3 "$store"/python-*/python.exe \
                         "$store"/python-*/bin/python "$store"/python-*/bin/python.exe; do
            [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
        done
    done
    return 1
}

# hermes_compose_env REPO DIALECT: print the environment of the installed state
# as a script for a shell of DIALECT (`sh` or `fish`).
hermes_compose_env() {
    local repo="$1" dialect="$2" python script
    python="$(hermes_bootstrap_python "$repo")" || {
        echo "no bootstrap Python found; run setup-hermes.sh" >&2
        return 1
    }
    script="$(PYTHONHOME= PYTHONPATH="$repo" "$python" -m pm.environments --format "$dialect")" &&
        [ -n "$script" ] || {
        echo "could not read pm env (run ./setup-hermes.sh first)" >&2
        return 1
    }
    printf '%s\n' "$script"
}

# hermes_apply_env SCRIPT: evaluate a script from `hermes_compose_env REPO sh`.
hermes_apply_env() {
    # Resolved before the eval replaces PATH.
    local cygpath name
    cygpath="$(command -v cygpath 2>/dev/null || :)"
    eval "$1"
    # The MSYS/Cygwin runtime hands a native Windows Python these variables in
    # Windows form (`C:\a;C:\b`) and converts them back only for its own
    # children. Exported verbatim, bash splits PATH on ':' and finds no commands.
    if [ -n "$cygpath" ]; then
        PATH="$("$cygpath" -u -p "$PATH")"
        for name in HOME TMPDIR TMP TEMP; do
            if [ -n "${!name-}" ]; then
                printf -v "$name" '%s' "$("$cygpath" -u "${!name}")"
            fi
        done
    fi
}

# hermes_activation_current REPO: status 0 when the inherited environment
# matches REPO's current inputs.
hermes_activation_current() {
    local repo="$1" sentinel stamps stamp input stamped=0
    [ -n "${__HERMES_ACTIVATED:-}" ] && [ -e "${__HERMES_ACTIVATED}" ] || return 1
    # activate.ps1 records a Windows path; Git Bash accepts it with slashes.
    sentinel="${__HERMES_ACTIVATED//\\//}"
    stamps="${sentinel%/*}/inputs"
    [ -f "$stamps/.project-root" ] && [ -f "$stamps/.test-environment" ] || return 1
    local owner="$repo" recorded
    recorded="$(< "$stamps/.project-root")"
    if command -v cygpath >/dev/null 2>&1; then
        owner="$(cygpath -am "$repo")" || return 1
        recorded="${recorded//\\//}"
        [ "${owner,,}" = "${recorded,,}" ] || return 1
    else
        [ "$(cd "$owner" && pwd -P)" = "$recorded" ] || return 1
    fi
    for stamp in "$stamps"/* "$stamps"/*/*; do
        [ -f "$stamp" ] || continue
        stamped=1
        input="$repo/${stamp#"$stamps"/}"
        if [ ! -e "$input" ] || [ "$input" -nt "$stamp" ] || [ "$input" -ot "$stamp" ]; then
            return 1
        fi
    done
    [ "$stamped" = 1 ]
}

# hermes_ensure_env REPO: leave this shell with REPO's environment, doing
# nothing when the inherited one is current.
hermes_ensure_env() {
    local repo="$1" script
    hermes_activation_current "$repo" && return 0
    # An ordinary git command must not bootstrap into the implicit user home.
    if [[ ${__HERMES_GIT_HOOK:-} == 1 ]] &&
       [[ ${HERMES_HOME:-} != *[![:space:]]* || ${HERMES_RUNTIME_DIR:-} != *[![:space:]]* ]]; then
        echo "git hook needs the Hermes dev environment: run 'source ./activate' at the checkout root, then retry" >&2
        return 1
    fi
    hermes_sync "$repo" || {
        echo "setup failed" >&2
        return 1
    }
    script="$(hermes_compose_env "$repo" sh)" || return 1
    hermes_apply_env "$script"
}
