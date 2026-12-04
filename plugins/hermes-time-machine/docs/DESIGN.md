# Design notes

## The gap

Coding agents now have write access to real repositories. The failure mode is
not that the model cannot edit files; it is that a bad edit lands before anyone
notices, and the recovery path assumes the user committed first.

Git covers committed history. It does not cover:

- uncommitted work,
- untracked files created by the agent,
- generated files that were never meant to be committed,
- the moment between "the agent ran a command" and "the user reviewed the diff".

Hermes already gives the user approvals and a tool-call trace. What it lacks is
a **restore point that exists before the damage**, and an honest account of the
damage a restore cannot reach.

## Why filesystem-first

A full time machine would snapshot RAM, process state and external services.
That is the wrong first version:

| Approach | Why not for the catalog MVP |
|---|---|
| CRIU / process checkpoint | Requires native binaries, root/privileged mode, and Linux-specific kernel features. Fails catalog rules on binaries and platform support. |
| MicroVM hot snapshots | Requires a VM provider and network credentials; not portable to the local CLI. |
| Conversation rewind | Hermes owns the session store. A plugin that rewrites it would be a core override and a data-loss risk. |
| External-service undo | There is no generic undo for a push, an email or a payment. Pretending otherwise is worse than saying so. |
| Git-only | Misses uncommitted and untracked state, which is exactly where agents operate. |

The filesystem is the part a plugin can snapshot safely, portably and without
privileges. It is also the part users care about most in the first minute after
an agent goes wrong.

## Architecture

```
pre_tool_call ──> policy.evaluate ──> checkpoint (tar.gz) ──> tool runs
                                                │
post_tool_call ─> effects.classify ─────────────┴──> effects.jsonl
                                                │
atm_rewind ─────> preview ──> confirm ──> move current -> trash/ -> extract
```

- **Hooks** are fail-open. A checkpoint failure never blocks a tool call and
  never bypasses an approval.
- **Tools** are explicit: the model can checkpoint, preview, restore, fork and
  inspect effects.
- **Storage** lives outside the install tree, so `hermes plugins update` and
  `remove` do not delete user data.

## Policy

Two triggers, because two different things go wrong:

1. **Risk trigger.** A terminal command matches a destructive or remote-write
   pattern, a write tool targets a path outside the workspace, or the command
   has a known irreversible effect. Score 0.75–0.90.
2. **Mutation trigger.** The first file-changing call of a turn (`write_file`,
   `patch`, `rm`, `mv`, `sed -i`, migrations, installs) takes one checkpoint.
   Later edits in the same turn reuse it.

The mutation trigger is what makes the tool feel automatic: the restore point
exists before the agent starts editing, not after the user notices. It is
bounded by `max_snapshot_mb` and pruned by `retention`, so a large repository
does not turn into an accidental backup service.

The hook never returns `block`. Blocking is Hermes' approval system's job; this
plugin only prepares the escape route.

## Effect ledger

A rewind that silently hides a `git push` is a lie. The ledger records:

- irreversible external effects (`git push`, `gh pr create`, `npm publish`,
  `docker push`, `kubectl apply`, `terraform apply`, cloud writes, HTTP writes,
  SQL writes, email, remote shell),
- reversible local destruction (`rm -rf`, `git reset --hard`, `git clean -f`),
- writes outside the protected workspace.

Each record carries `ts`, `tool`, `session_id`, `turn_id`, `checkpoint_id`,
`workspace`, `kind`, `reversible`, `reason` and `evidence`. The `workspace`
field is what keeps one project's `git push` from blocking another project's
rewind: the plugin module is process-global, a gateway is not.

### Control records are the anchor

`effects.jsonl` is append-only and also holds two *control* kinds:
`checkpoint` and `rewind`. They are written by the plugin itself, not by
`post_tool_call`, and `read_effects()` filters them out so "how many effects
under C" keeps its plain meaning.

They exist because "effects since checkpoint C" must be a **position**, not a
clock. Comparing `ts >= created_at` mis-files anything written in the same
timestamp tick as the checkpoint, and clock skew across processes makes it
worse. `storage.effects_after(C)` walks the ledger from C's anchor record
onward; older ledgers without anchors fall back to `created_at`, then to the
first effect attributed to C. `reversal_plan(C)` returns that window reversed
(newest first), split into `reversible` and `irreversible`, plus `anchored`, so
a caller can tell whether it got a real boundary or a best guess.

Effects record the `status` the tool reported. A failed attempt is still
recorded — a `git push` that errored may have applied part of its refspec set —
so the reader can weigh it instead of the ledger guessing. The hooks stay
fail-open: a classification or checkpoint error never reaches the agent, but it
is logged, because a hook that fails silently is indistinguishable from a turn
that had nothing to record.

A rewind appends its own `rewind` control record with what it reversed
(`reversed_count`, `reversed_order`, `irreversible`, `acknowledged`). A *failed*
rewind appends nothing — history is never edited to look successful.

`atm_rewind` previews by default and refuses to restore while irreversible
effects exist after the checkpoint. `allow_irreversible=true` does not undo
them; it acknowledges them. That distinction is the core of the product.

### What counts as an effect

Classification is per **shell segment**, keyed on `argv[0]`, with operands
resolved against the workspace — not substring matching over the whole command
line. Both error directions matter: a false negative hides damage (`rm -rf
/etc` filed as "reversible"), and a false positive blocks the product's headline
action (`git log --grep mail` filed as "sent an email").

Consequences:

- `rm -rf` **inside** the workspace is `workspace_delete`, `reversible: true` —
  a restore really does put those files back.
- `rm -rf` **outside** it is `outside_workspace_delete`, `reversible: false` —
  nothing in the checkpoint can bring it back.
- `git reset --hard` / `git clean -f` are confined to the workspace and
  recorded reversible; `git push` is not.
- Command *names* are matched against `argv[0]` only, so `ls ~/mail` and `grep
  mail notes.txt` are not emails, while `sendmail`, `mail`, `mutt`, `msmtp` and
  `swaks` are.

### Invariants

I1 — every effect is attributed: either it has a `checkpoint_id`, or it is
explicitly marked `uncheckpointed: true` with a reason. I2 — a rewind reverses
effects in order and never rewrites them.

`storage.check_invariants()` enforces I1 by conservation, not by tautology:
`attached + claimed_uncheckpointed` must equal the record count. Earlier
versions defined `uncheckpointed` as "checkpoint_id is None", the exact
complement of `attached`, so the check could never fail. Violations now carry
`index`, `kind` and `ts`.

## Safety model

`assert_safe` refuses to protect:

- filesystem and drive roots,
- the home directory,
- directories that contain the home directory,
- system directories,
- workspaces that overlap the plugin data directory.

A restore moves the current contents to `trash/` before extracting. If
extraction fails, it moves back exactly the entries it moved and leaves the
excluded ones alone: they were never moved, so there is nothing in `trash/` to
restore them from. Deleting them in the rollback path would turn a failed
restore into the loss of, say, `.git` — the one directory the user cannot
reconstruct. The response reports them as `preserved_entries`.

Two further refusals exist because a rewind is destructive by nature:

- **A checkpoint from another workspace is refused.** Manifests record the
  absolute path they were taken from; restoring one elsewhere would replace
  this project's files with another project's contents. `allow_workspace_mismatch`
  is the escape hatch for a genuinely moved project.
- **`atm_list` and the default rewind target are scoped to the current
  workspace.** A fresh workspace has no restore point and says so, instead of
  offering the newest checkpoint from an unrelated project.

Trash keeps the last 10 rewind backups.

## Evaluation

Measured on the demo workspace (2 files, ~300 bytes) on Windows, Python 3.14:

- checkpoint creation: < 10 ms,
- restore: ~18 ms,
- policy evaluation: microseconds, no filesystem walk.

The integration suite loads the plugin through the real Hermes
`PluginManager`, fires the real hooks and calls the tools through
`tools.registry`; it is not a mock of the plugin API.

## Testing the plugin

```bash
./scripts/test.sh              # 33 tests, uses the repo venv when present
./scripts/test.sh -k ledger    # anything after the script goes to pytest
```

`scripts/test.sh` exists because a plain `pytest` cannot collect this plugin.
`plugins/` is a Python package and this directory's name contains a dash, so
pytest's default *prepend* import mode walks the parent chain, treats the
plugin root as a package and imports `__init__.py` as a test module — every
test errors with `attempted relative import with no known parent package`
before it runs. `--import-mode=importlib` imports test modules by path and
skips that machinery. It cannot live in `pytest.ini`: `--import-mode` is parsed
before the config file is read, and adding an ini here moves pytest's rootdir to
this directory, which puts it straight back in the package chain. Hence a
script rather than a config file.

| File | Covers |
|---|---|
| `tests/test_hermes_integration.py` | Loads the plugin through the real `PluginManager`, calls the five tools via `tools.registry`, fires both hooks. |
| `tests/test_integration_scenarios.py` | Ledger anchoring, effects-after ordering, rewind recording, failed-restore rollback, cross-workspace refusal, policy triggers, fail-open hooks. |
| `tests/test_smoke.py` | Checkpoint/rewind round trip, irreversible blocking, path traversal, id validation. |
| `tests/test_effect_ledger.py` | Append/query/replay/invariant behaviour of `storage`. |

A green suite is not evidence on its own. Each scenario test above was checked
against a deliberately broken copy of the plugin (dropped `.git` preservation,
forward-ordered reversal, missing ledger anchor, missing workspace guard,
unrecorded reversal, silently swallowed hook failure) and goes red for every
one.

## Limitations and next steps

- **No RAM/process snapshot.** The roadmap is to use Hermes' existing remote
  backends (Modal/Daytona) for hot pause, not native binaries.
- **No conversation rewind.** That belongs in Hermes core or a session hook.
- **No incremental snapshots yet.** v0.2 will use content-addressed chunks.
- **Large repositories.** `max_snapshot_mb` protects the user; a future version
  should measure incrementally and snapshot only changed paths.
- **Windows metadata.** tar preserves paths and content; ACLs and some file
  attributes are not restored.

The Spanish research report that motivated these choices lives outside this
repository (`informe-time-travel-rollback-nov2026.md`).
