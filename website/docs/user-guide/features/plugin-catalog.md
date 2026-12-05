---
sidebar_position: 13
sidebar_label: "Plugin Catalog"
title: "Plugin Catalog"
description: "Give Hermes new powers with reviewed plugins you can install in one click"
---

# Plugin Catalog

The plugin catalog is a curated, human-reviewed directory of Hermes plugins you
can install by name with a single command:

```bash
hermes plugins install <name>
```

Browse it on the **[Hermes Marketplace](https://hermes-agent.nousresearch.com/marketplace)**, with search, categories,
tier labels (Official / Verified / Community) and an install button or CLI command
for every entry. Each entry has its own page at `/marketplace/<name>` with the
description, the pinned commit, optional screenshots, the README from the
reviewed commit and more plugins by the same maintainer. The Marketplace reads
the same catalog files, so a merged PR is the only way a listing changes.

The catalog complements — it does not replace — the existing
[plugin system](plugins.md). Anything you can install from the catalog is a
normal plugin under the hood; the catalog just adds discovery and a review
layer on top.

During desktop onboarding, the setup guide can also offer catalog plugins and skills through an
approval card. Each row installs into your `default` profile only when you click Install, at the
same reviewed commit this page describes.

## What's in an entry

Each catalog entry is a small YAML file in the
[`plugin-catalog/`](https://github.com/NousResearch/hermes-agent/tree/main/plugin-catalog)
directory of the hermes-agent repository, declaring:

| Field | Meaning |
|---|---|
| `name` | The catalog key you pass to `hermes plugins install` |
| `description` | One-line summary shown on cards and in the install prompt, including any reviewer disclosure |
| `repo` | The plugin's public git repository |
| `sha` | The **exact 40-hex commit** that was reviewed — installs check out this pin, not a branch tip |
| `subdir` | Path to the plugin inside the repo for monorepos — a plain relative path matching `[A-Za-z0-9._/-]+` (no `..`, `.`, empty segments, absolute or backslash forms) (optional, default repo root) |
| `tier` | `official` (maintained by NousResearch), `verified` (verified by the Nous team to come from the reputable company whose product it integrates), or `community`. Only Nous maintainers set `official` or `verified` |
| `category` | Browse shelf: `desktop` (default), `memory`, `platform`, `web`, `tools`, `voice`, `automation`, `models` or `general` |
| `maintainer` | Who owns the plugin |
| `capabilities` | Declared tools, hooks, middleware, and required env vars |
| `requires_hermes` | Minimum Hermes version, e.g. `>=0.19` (optional). Enforced: installing on an older Hermes is refused with the version it needs, and `hermes plugins update` keeps the installed version until you update Hermes. `search` and `info` still list the entry, marked as needing a newer Hermes |
| `platforms` | OS restrictions, empty = all (optional) |
| `title` | Human name shown on cards, e.g. `NVIDIA App` (optional; defaults to `name`) |
| `onboarding` | `true` offers the plugin on the desktop onboarding card, beside the hosted connectors, on the platforms it lists. Curated: official or verified entries only (optional, default `false`) |
| `default` | `true` installs and enables the plugin in every Hermes home, once: at the end of an install (or on first start for Desktop, Docker, Nix and Termux), on `hermes update` when it became a default since, and when a profile is created. Removing or disabling it sticks. Official or verified entries only; nothing is fetched where `security.allow_lazy_installs` is off (optional, default `false`) |
| `docs_url` | External documentation link (optional) |
| `known_issues` | Short notes shown at the install prompt, e.g. an unsupported install mode. Informational; they never block the install (optional) |
| `version` | Human-readable label for the pinned sha, e.g. `"1.4.0"`; shown as `1.4.0 @ abcd1234` in the CLI, on the catalog card and on the Desktop **Update to** button (optional, cosmetic) |
| `image` | Banner image for the catalog card and the plugin page hero, shown at 2:1 (1200×600 works; other shapes are centre-cropped); an `https` URL on `raw.githubusercontent.com`, `github.com` or `*.githubusercontent.com` (optional). Pin it to the entry's commit (`raw.githubusercontent.com/owner/repo/<sha>/...`) so it never changes under the review |
| `screenshots` | Up to 6 images shown as a gallery on the plugin page, same host rule as `image` (optional). Pin them to the entry's commit too |
| `readme` | The plugin page renders the repository README (the entry's `subdir` first, else the repo root) by default. It is fetched **from the pinned commit** at docs build time — never from a branch — so the page shows the README the reviewer read and changes only when the pin does. Set `false` to hide it. GitHub and GitLab repos (optional, default `true`) |

## Trust model

The catalog is designed so you know exactly what you're installing:

- **Human-merged admission.** Every entry (and every pin update) lands via a
  pull request reviewed by a maintainer. Nothing enters the catalog
  automatically.
- **Exact SHA pins.** Entries pin a specific commit, not a branch. A plugin
  author pushing new code to their repo does **not** change what the catalog
  installs — updating the pin requires another reviewed PR.
- **Scanned at admission, trusted at install.** Admission CI runs the same
  security scanner the installer runs (`hermes plugins validate` includes a
  `security scan` check): a `dangerous` verdict fails the entry, `caution`
  findings are listed for the reviewer. Because the reviewer saw them, a
  catalog install checked out at exactly the pinned SHA does not stop to ask
  about `caution` again; `dangerous` still blocks, and anything installed from
  a raw URL or at another revision gets the normal prompt.
- **Desktop plugins run with the app's authority — review is the boundary.**
  A plugin's `desktop/plugin.js` is evaluated inside the Desktop app itself,
  in the same realm as the app's own code: there is no sandbox, and it can
  do anything the app can (gateway RPC, the full `window.hermesDesktop`
  bridge, storage of other plugins). What protects you is the trust model
  above — a human read the exact pinned commit, and the install is that
  commit — plus two tripwires: admission's `desktop surface` lint refuses
  the obvious moves outside the plugin SDK (`eval`, importing anything
  other than `@hermes/plugin-sdk`/`react`,
  including remote scripts), and the app's loader refuses every non-SDK
  import again at load time. The lint reads a `<script` regex — a literal, or
  the pattern string of a `new RegExp(...)` passed straight to
  `.replace()`/`.split()`/`.match()` or used as `.test()`/`.exec()` — as the
  sanitiser it is, not as injection; a `<script` string written into the DOM,
  including one built from `new RegExp(...).source`, still fails. Treat the
  lint as a review aid, not a
  guarantee; give Desktop halves the same scrutiny you'd give a Python half.
- **No runtime overrides of Hermes.** Listed plugins extend Hermes through
  its public surfaces (hooks, middleware, provider profiles, Desktop SDK slots)
  and never replace core functions, methods or Desktop UI in place: two plugins
  patching the same seam would break each other, and a core release could break
  both. Admission's `no core override` check refuses Python that rebinds Hermes
  modules, classes or their tables at runtime, and the `desktop surface` lint
  refuses `desktop/plugin.js` code that queries the app's own markup to restyle,
  hide, click or rewrite core UI.
- **Capability declarations.** Entries state up front which tools, hooks, and
  middleware the plugin provides and which environment variables (API keys
  etc.) it needs, so you can judge its blast radius before installing.
- **Removed list.** Plugins pulled from the catalog (for example after a
  security incident) go on `plugin-catalog/removed.yaml` with a reason and
  date. Matching is by name or repository identity — `git@`, `ssh://`,
  `http://` and `www.` spellings of the same repo all match. The installer
  refuses to install anything on the removed list, and a plugin that lands on
  the list *after* you installed it stops updating, cannot be enabled and is
  refused at load time (`hermes plugins remove <name>`, or reinstall with
  `--allow-removed` to keep it knowingly).
- **Installed ≠ enabled.** Installing a catalog plugin puts it on disk; like
  any plugin it must still be enabled before it loads. See
  [Plugins → Enabling and disabling](plugins.md).

:::warning Catalog review is a point-in-time review
A catalog entry means the pinned commit was looked at by a human, capability
declarations were checked, and the repo met the submission bar. It is not a
security audit, and it says nothing about other commits in the same
repository. Review the code of anything you give credentials to.
:::

## Installing from the catalog

```bash
# Install a reviewed catalog entry by name (checks out the pinned SHA)
hermes plugins install <name>

# Then enable it, as with any plugin
hermes plugins enable <name>
```

The install prompt shows the entry's capability summary — declared tools,
hooks, and required env vars — before anything is cloned. In a terminal it
then asks "Enable now?", so the two commands above are one step when you
answer yes (`--enable` / `--no-enable` answer it for scripts).

The catalog name and the plugin's own manifest name can differ. Every later
command (`enable`, `disable`, `show`, `capabilities`, `update`, `remove`)
accepts either one: the catalog name resolves through the install record
Hermes wrote when it cloned the entry, never through a file in the plugin's
own repo. For example the `touchdesigner` entry (a portable Agent Plugins v1
package that bundles the twozero MCP server with the `touchdesigner-mcp`
skill) installs as `td`, kept short so its generated MCP tool names stay
under provider function-name limits:

```bash
hermes plugins install touchdesigner
hermes plugins enable touchdesigner   # same as: hermes plugins enable td
```

In the Desktop app a package with both an agent half and a Desktop half
(`desktop/plugin.js`) is one row with one switch per half. Turning the
package on (installing it from the install dialog, which turns it on, or
the row's **Agent** switch) turns its Desktop half on as well, unless you
switched that half off yourself. Turning it off stays per half, because the
Desktop half is shared by every profile.

Portable packages can also carry a stdio MCP server. The `snyk` entry pins the
Snyk CLI (`npx -y snyk@<version> mcp`) and bundles the `snyk-security-scan`
skill, so one install gives Hermes code, dependency, container and IaC scanning
plus the workflow for using it; the catalog name and manifest name match:

```bash
hermes plugins install snyk
hermes plugins enable snyk
```

### Example: an entry with its own runtime

Some catalog plugins are *clients* for a program you install separately.
`load-lock` is that shape: the entry contributes 19 `load_lock_*` tools, four
hooks and a Load Lock dashboard tab, and every tool shells out to the
`load-lock` CLI (Node >= 20), which keeps state in a per-user daemon on a Unix
socket. The budget that daemon hands out is machine-wide and cooperative —
Hermes, Claude Code, Codex, Cursor and plain MCP clients share one heavy-work
queue — so builds and test suites take turns instead of thrashing the box. It
does **not** lock plugin loading; Hermes's own catalog and config reads are
unaffected.

The program first, then the entry:

```bash
# Node >= 20; the plugin needs CLI 1.7.1 or newer
npm install -g @aron98/load-lock@1.7.1

hermes plugins install load-lock
hermes plugins enable load-lock
```

Installing the plugin without the CLI is safe but inert: it loads, and each
tool fails closed with exit code 70 rather than pretending it queued work.

```json
{"ok": false, "exit_code": 70, "error": "no load-lock runtime found: no `load-lock` >= 1.7.1 on PATH, no known runtime copy in ~/.local/state/load-lock, and the npx fallback is disabled (enable the auto_install setting or run `npm i -g @aron98/load-lock`)"}
```

#### Settings

`hermes plugins config load-lock` lists them; the values live under
`plugins.entries.load-lock.settings` in `config.yaml`.

| Setting | Default | Effect |
| --- | --- | --- |
| `load_lock_command` | empty | Argv prefix to launch the CLI instead of the resolution ladder (PATH, then a known runtime in the state dir, then pinned `npx`). Set it for a wrapper or a non-PATH install. |
| `auto_install` | `false` | Let the plugin fetch the pinned package with `npx` when no local runtime exists. This is a network call to the npm registry, so it is off by default. |
| `pool` | `heavy` | Pool that `load_lock_acquire` takes permits from. |
| `heartbeat` | `true` | Renew untracked-permit leases for live sessions, so a dead agent cannot strand one. |
| `env_passthrough` | empty | Extra variable names for commands started by `load_lock_run_with_permit`, on top of the allowlist (`PATH`, `HOME`, locale, temp dirs, `LOAD_LOCK_*`, toolchain roots such as `JAVA_HOME`). Provider API keys are not passed unless you name them here. |
| `inject_policy` | `true` | Inject the short policy brief into the first turn of every session and again after compaction. |

A changed `load_lock_command` takes effect at the next gateway or session
start — the resolved launcher is cached per process.

#### The permit lifecycle

`load_lock_acquire` is the only door to the budget. Pass a reason and a stable
`op_key`; asking twice with the same key returns the pending request instead of
queueing a second one:

```text
load_lock_acquire(reason="full test suite", op_key="test/all")
```

With capacity free it grants at once, and the permit starts a 120 s start
deadline:

```json
{"ok": true, "exit_code": 0, "state": "granted", "request_id": "req_7cd5b48e…", "pool": "heavy", "permit_token": "prm_1c3c…", "start_deadline": 1796446795056}
```

The token is the credential for `release`, `run_with_permit`, `attach_pid` and
`mark_started`; it is shown abbreviated here.

On a busy machine the same call queues — exit code 68, and still `ok: true`,
because queuing is a normal outcome, not a failed tool call:

```json
{"ok": true, "exit_code": 68, "state": "queued", "queue_position": 1, "request_id": "req_95697e8a…", "next_action": "Keep doing light work. Capacity will be offered to you in FIFO order; check load_lock_pending at tool boundaries or pass wait_ms next time."}
```

While queued, keep doing light work; offers arrive in the `pending` section of
load-lock tool results and expire after 30 s, after which the request *pauses*
until `load_lock_rejoin`. Out of light work, `load_lock_wait_for_turn` is a
bounded sleep that auto-claims for you.

That sleep has a ceiling you have to respect yourself. Both wait tools default
to `timeout_ms: 600000`, but Hermes abandons a sequential tool call after
**420 s** (`timeouts.tools.sequential_call` in `config.yaml`) and a plugin
cannot add itself to that deadline's exemption list — so a wait left at its
default is cut off at 420 s with a generic tool timeout instead of the
`still_queued` result below, and the `load-lock wait` child keeps running
unattended, able to claim an offer nobody is listening for. Keep the bound under
240 s and re-issue it for as long as the queue is still where you are:

```text
load_lock_wait_for_turn(request_id="req_95697e8a…", timeout_ms=240000)
```

`still_queued` is a checkpoint, not a failure: it means the wait spent its bound
without capacity arriving, and calling it again is the correct next move. Under
`npx` each round trip also costs ~6 s of CLI startup, so a 240 s bound is a
little under four minutes of actual queueing.

Start the heavy command under the permit with `load_lock_run_with_permit`. It
runs on this host in its own process group, returns a job immediately, and
releases the permit when the job exits — so do not release it by hand:

```json
{"ok": true, "job_id": "job_70449_sldsi4", "state": "running", "running": true, "note": "Background job started under permit. Do NOT release the permit manually — it auto-releases when the job exits. …"}
```

Then sleep through the run instead of polling `job_status`:

```json
{"ok": true, "state": "finished", "job_id": "job_70449_sldsi4", "exit_code": 0, "output_tail": "example-job-ok\n", "duration_ms": 6235, "permit_released": true, "next_action": "The work is done and the permit has been released."}
```

`load_lock_status` is the machine-wide view (capacity, holders, offers, FIFO
queue, paused requests); `load_lock_pending` is yours alone. The rest of the
surface — `claim`, `decline`, `cancel`, `attach_pid`, `mark_started`,
`job_status`, `job_stop`, `inspect_machine`, `get_config` and `configure`,
`agent_guide` — follows the same playbook, which the policy brief summarises at
session start and `load_lock_agent_guide` prints in full.

Two hooks matter beyond the tools. `pre_llm_call` injects that brief; when it
is off, nothing tells the model the queue exists. `pre_tool_call` gives
`load_lock_run_with_permit` the same dangerous-command gate as the `terminal`
tool: a command the detector flags is escalated to the usual approval prompt
with a rule key such as `load-lock:delete in root path`, while ordinary heavy
work like `npm test` passes silently. `on_session_end` cancels this session's
queued requests and `post_compaction` re-arms the brief.

#### Compatibility

- The entry requires Hermes >= 0.23.0 and the version is checked before the
  clone; an older one is refused with
  `load-lock needs Hermes >=0.23.0; this is <version>.`
- `platforms: [linux, macos]`. Elsewhere the catalog refuses the install
  instead of attempting it:
  `Plugin 'load-lock' is unavailable on win32; supported platforms: linux, macos.`
  The CLI has a named-pipe transport that is unit-tested but has not been
  verified on a Windows host, which is why the entry does not claim the
  platform.
- The CLI needs Node >= 20 and is installed separately, as above.
- `load_lock_run_with_permit` executes on the host, so it only works when the
  terminal backend is `local`. Under `docker`, `ssh`, `modal` or any other
  sandbox it refuses (`…refused: Hermes's terminal backend is 'docker', and
  this tool would run the command on the host, outside that sandbox.`) and
  tells you to use `load_lock_mark_started` → the `terminal` tool →
  `load_lock_release` instead.
- The daemon is per user: state in `~/.local/state/load-lock` with a Unix
  socket beside it. `LOAD_LOCK_STATE_DIR` and `LOAD_LOCK_SOCKET` redirect both,
  which is how a test run stays clear of real permits.
- No credentials, no telemetry. The only network call the plugin can make is
  `auto_install`'s npm fetch.
- The Desktop pane and the Load Lock status chip ship disabled, like every
  Desktop half; enable them once under **Capabilities ▸ Plugins**.

#### Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| Every tool returns exit code 70, "no load-lock runtime found" | The CLI is missing or older than 1.7.1. Install it globally, point `load_lock_command` at your copy, or turn on `auto_install`. |
| The same exit-70 result from `load_lock_acquire` also says "Your request was paused (offer expired or declined)" | Cosmetic in 1.7.1: the rejoin hint is appended even when nothing was queued. When `ok` is `false`, trust the error, not the `next_action`. |
| `load_lock_run_with_permit` refuses: "terminal backend is 'docker'" | Run it on a `local` backend, or keep the permit and use `mark_started` + `terminal` + `release`. |
| A permit is held by a session that is gone | `load-lock recover` lists holders with diagnostics; `load-lock recover force-release --id <request_id>` frees a stuck one; `load-lock doctor` reports state dir, socket and daemon versions. A granted permit that never starts is reclaimed after the 120 s deadline anyway. |
| A queued request never moves | `load-lock status` shows the holder and the FIFO order; an unclaimed offer pauses the request after 30 s — call `load_lock_rejoin`, or let `load_lock_wait_for_turn` do it. |
| A wait call ends in a tool timeout after ~7 minutes of queueing, with no `still_queued` result | The wait tools' default `timeout_ms` is 600000, longer than Hermes's 420 s sequential-tool deadline (`timeouts.tools.sequential_call`), which plugins cannot opt out of — the host abandons the call and the CLI wait keeps running unattended. Pass `timeout_ms` yourself (240000 or less) and re-issue while the queue is still where you are. |
| The Desktop pane or status chip is missing | The Desktop half ships disabled; enable it under **Capabilities ▸ Plugins** and reopen the app. |

The full playbook lives upstream: `load-lock agent-guide` on the CLI, or
`load_lock_agent_guide` from an agent session.

### Platform plugins whose credentials are already set

When the gateway starts (or rescans a served profile after its `.env` changes), it looks for
`category: platform` entries whose `capabilities.requires_env` variables are all set for that profile
while the plugin is not installed. A `default: true` entry (official or verified) is installed then, so
its adapter starts in the same gateway start. Any other entry is never installed unattended: the gateway
logs, and the profile's next chat shows, one line naming `hermes plugins install <name>`. A plugin that
was installed automatically once and then removed, or that `plugins.disabled` names, is left alone, and
nothing is fetched where `security.allow_lazy_installs` is off.

### Updating a catalog install

`hermes plugins update <name>` never runs `git pull` for catalog installs —
it compares your installed pin against the current catalog pin and, when the
catalog moved (via a reviewed PR), prepares and dependency-validates the new SHA
before publishing it. Your
enabled/disabled state is preserved, and so are files the plugin's repo does
not track (the `config.yaml` created from its `.example`, data files, `.env`).
Symlinks among those untracked files are never followed into the new code: the
update stops before publishing and names them, so replace each with a regular file.
Dependency and cache directories (`.venv/`, `venv/`, `node_modules/`, tool caches)
are not carried at all, links included; the updated plugin rebuilds its dependencies.
For monorepo/subdirectory installs, which do not carry a local Git checkout,
update preserves user-state files the new revision does not ship. Plugin code and
control surfaces remain revision-owned and are not resurrected from the old install:
source files (Python, JavaScript/TypeScript including `.mjs`/`.cjs`/`.jsx`/`.tsx`,
shell, Ruby, Perl, PHP), the top-level `dashboard/`, `desktop/`, `skills/`,
`sidecar/` and `node_modules/` directories, the plugin manifest, `mcp.json` and
dependency metadata (`pyproject.toml`, `package.json`, lockfiles). If a user-state
path conflicts with the new tree's file/directory layout, the update stops before
publication so the installed copy — and the user's data — remain intact.
Edits you made to *tracked* files are not carried onto the new code; copies are
saved under `~/.hermes/plugins-backup/<name>-<sha>/` and the update warns you.
If the new pin renames the plugin's manifest, the old directory is removed and
your enabled flag follows the new name. `hermes plugins list` shows catalog
installs as `catalog:<tier>@<sha>` so you can see provenance at a glance.

PM validates the dependencies of an active plugin before its new code replaces
the installed version. A version, scan, dependency, or publication failure keeps
the working code and dependency selection. Disabled plugins stay disabled.
Provenance is recorded by the installer in `~/.hermes/plugins/.install-metadata.json`,
outside the plugin's own tree — a repository cannot ship a file that makes it
look like a reviewed catalog install. (The `.hermes-catalog.json` inside the
plugin directory is a convenience copy only.) Installing a catalog entry with
`--ref <sha>` records the SHA you actually checked out, so `list`, the Desktop
Plugins tab and `update` all report it as off the reviewed pin.
Custom Git plugins retain their recorded Git/feed update policy but use the same
PM validation and publication path.

### Names not in the catalog

A bare name that isn't a catalog entry is an error: there is no second,
unreviewed name index. Install such plugins by `owner/repo` or Git URL instead
(custom source, see below), or submit them to the catalog.

### Live refresh

The docs build publishes the catalog as one JSON document
(`https://hermes-agent.nousresearch.com/docs/api/plugin-catalog.json`).
`search`/`install`/`update` fetch it at most every six hours and cache it under
`~/.hermes/cache/`, so new entries and removals reach installed clients without
updating Hermes. Offline, the cached copy is used for up to 24 hours, then the
copy shipped with your checkout takes over (a failed fetch is remembered for a
minute, so `plugins list` and the dashboard's Plugins page pay at most one
connection timeout, not one per installed plugin). When the cached document and
your checkout disagree on an entry's pin, the newer of the two wins — a git
checkout whose catalog was committed after the document was published (a fresh
`hermes update`) installs its own pin, never the cached older one. Removals
from the in-tree list and the live list are always both enforced, whatever the
cache's age.

### Custom git URLs are different

`hermes plugins install <git-url>` still works for any repository, but it
bypasses the catalog entirely:

- **No review** — you get whatever is at the branch tip, not a reviewed pin.
- **A warning banner** is shown to make clear the code is unvetted.
- The removed list is still consulted (a known-bad repo is refused by URL).

Use the git-URL path for your own plugins and repos you already trust; use the
catalog for discovery.

## Submitting a plugin to the catalog

Submissions are pull requests that add one `plugin-catalog/<name>.yaml` file.
The complete guidelines live in
**[Submitting to the plugin catalog](../../developer-guide/plugins/catalog-submission.md)**:
what to check before you submit, how the PR and review work, every admission
rule, and how pin updates, delisting and removal work. That page mirrors the
canonical rules in the
[plugin-catalog README](https://github.com/NousResearch/hermes-agent/tree/main/plugin-catalog).

In short, a listed plugin is submitted by its owner (or added in a reviewed
maintainer sweep), lives in a public repository, pins an exact commit, passes
`hermes plugins validate` in catalog CI, never updates itself, and extends
Hermes only through public hooks and the Desktop SDK, never by patching core
code or Desktop UI at runtime.

## See also

- [Plugins](plugins.md) — the plugin system itself: manifest format, enabling,
  configuration
- [Built-in Plugins](built-in-plugins.md) — plugins that ship with Hermes
- [Build a Hermes Plugin](../../developer-guide/plugins/index.md) — write your own
- [Hermes Marketplace](https://hermes-agent.nousresearch.com/marketplace) — browse the catalog
- [Submitting to the plugin catalog](../../developer-guide/plugins/catalog-submission.md) — admission rules and the submission guide
