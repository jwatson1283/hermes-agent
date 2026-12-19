---
sidebar_position: 14
sidebar_label: "MORPH"
title: "MORPH"
description: "Human-approved, verified actions: an approval gate between the agent and the APIs it can write to, installed from the plugin catalog"
---

# MORPH

MORPH is a [catalog plugin](plugin-catalog.md) — an approval gate between the
agent and the writable APIs it can reach. It does not add a model, a provider
profile, or any model IDs: the agent keeps using whatever model Hermes is
already configured with. MORPH adds tools, hooks, a dashboard and a `/morph`
slash command, and a human approves every write.

The shape of it: the agent can read and can *propose* changes. It has no tool
that approves, and it is never given the token an approval needs. A human
reviews each proposal in the dashboard — seeing the exact before and after —
then MORPH writes the change and re-reads the record from the API. It reports
the result **verified** only when the record now matches what the operation
promised.

MORPH works with a GitHub repository or with any service that publishes an
OpenAPI document. From the API schema it learns what can be read and what can
be safely changed; only operations with a checkable effect are offered. For
GitHub issues those are close, close as not planned, reopen, set labels, set
title, assign, and unassign.

## Requirements and install

- Hermes **>= 0.19** (the catalog entry requires `>=0.19.0`).
- No environment variables are required by the plugin manifest. GitHub writes
  need a token in `GITHUB_TOKEN` (or a prompt); public repositories can be
  read anonymously without one.
- No middleware, no core overrides, no Desktop plugin. MORPH is a standalone
  plugin with its own dashboard.

Install from the catalog, which pins an exact reviewed commit (not `main`):

```bash
hermes plugins install morph
```

Or install from the [Hermes Marketplace](https://hermesagent.com/marketplace)
entry, which reads the same catalog. The plugin ships as version `1.0.0` and
the catalog pins commit `1a3a8bce10d5d5b14bd3ae3cddc908199fe2f90c`. An
install checks out that SHA; later commits on the plugin repository do not
change what you have until a reviewed catalog re-pin lands (and auto-update
moves you only when the catalog pin moves).

To try the whole loop with no account and no key, use the bundled offline
sandbox — three local loopback services:

```bash
hermes morph up
hermes morph connect sandbox
```

Stop the sandbox with `hermes morph down` (or leave it running; it is local
and starts only on `hermes morph up`).

## Connect a source

```bash
hermes morph connect github owner/name
hermes morph connect openapi https://example.com/openapi.json
```

- GitHub: a token unlocks writes; without one, reads still work on public
  repositories. The token is read by name through Hermes' secret scope
  (`GITHUB_TOKEN` by default), never from `.env`, `auth.json`, or a direct
  credential-store read, and MORPH never logs, stores, or returns it.
- OpenAPI: point it at an OpenAPI document and MORPH derives the read/write
  surface from the schema.

Connections and their tokens are stored in MORPH's own plugin-data directory.
The bundled demo services (offline sandbox) keep their data under the same
plugin data directory, not in a shared `~/.morph-demo`.

## State a goal

```bash
hermes morph goal "Close the stale issues in owner/name and label the rest"
```

or use `/morph` in chat, or let the agent call `morph_plan_workspace` with a
plain-language goal. MORPH composes a workspace — tables, boards and charts —
over the connected data. Use `morph_discover` first to see what the connected
apps can do (entities, fields, enum values, relationships, operations), then
`morph_plan_workspace` to shape the workspace, and `morph_workspace_state` to
see every block, its live value, which apps answered or failed, and pending
actions. `morph_refresh` re-reads every app and reports what was added,
removed, or modified per entity.

Read a single record with `morph_inspect_record` (`source`, `entity`,
`record_id`); it returns field types and the operations that could be
proposed, each marked allowed or not allowed with a reason.

## Propose — the agent never writes

The agent calls `morph_propose_action` with `source`, `entity`, `record_id`,
`operation`, and optionally `params`, `reason`, and `idempotency_key`. The
plugin validates the parameters, checks that the role may ask, re-reads the
record, and creates a **human proposal**. No tool approves anything.

| Tool | Required params | Optional | What it does |
|---|---|---|---|
| `morph_discover` | — | `refresh` | List connected apps and what they can do: entities, fields, enum values, relationships, operations. |
| `morph_plan_workspace` | `goal` | `preserve_context` | Compose or transform a workspace: sections/blocks/titles over the connected data from a plain-language goal. |
| `morph_workspace_state` | — | `include_rows`, `refresh` | Current workspace: goal, revision, every block with live values, which apps answered/failed, pending actions. |
| `morph_refresh` | — | — | Re-read every app; report records added/removed/modified per entity plus failing apps. |
| `morph_inspect_record` | `source`, `entity`, `record_id` | — | Read one record from its own app with field types and the operations that could be proposed (each allowed/not allowed with reason). |
| `morph_propose_action` | `source`, `entity`, `record_id`, `operation` | `params`, `reason`, `idempotency_key` | Validate params, check the role may ask, re-read the record, create a human proposal; the agent never writes. |
| `morph_verify_action` | `proposal_id` | — | Re-read the record and compare with what the operation promised; report proposal status and whether it matches. |

The plugin registers exactly these seven tools. There is no approve tool, and
the manifest declares no middleware.

## Approve — a human decides

Approvals happen in the dashboard or at the terminal, never in the agent loop:

- **Dashboard** — five views: Workspace, Connections, Approvals, Activity,
  Context. Open an approval to see the exact before and after, then approve or
  reject. Activity is the hash-chained audit log of proposals, approvals, and
  results.
- **Terminal** — `hermes morph approve` is the only write path outside the
  dashboard. It deliberately refuses without a terminal, requires interactive
  confirmation, and never prints a token an agent could reuse. `hermes morph
  approve-batch` covers several pending approvals in one review.

After a human approves, MORPH writes the change and calls
`morph_verify_action` with the `proposal_id`. It re-reads the record from the
API and reports `verified` only if the result matches what was promised; if it
does not match, the proposal is reported as not verified rather than assumed
successful.

## Hooks and dashboard surface

MORPH registers three hooks: `on_session_start`, `pre_tool_call`, and
`post_tool_call`. These are plugin registration hooks (startup, tool-call
guards, and post-tool observations), not a separate provider hook. The
plugin's dashboard exposes the state, discovery, proposals, record, verify,
audit, doctor, goal, refresh, context, propose, approve, approve-batch,
reject, revision-restore, and reload routes behind those five views.

The plugin also ships three workflow skills: `connect-an-application`,
`triage`, and `verified-change`.

## Security notes for this pin

The catalog entry pins a commit that includes the review fixes for the two
issues raised before merge:

- **Secret scope is fail-closed.** Credentials are read through
  `agent.secret_scope.get_secret` by environment-variable name. The plugin no
  longer falls back to the bare process environment when the scope returns
  nothing — a multi-profile Hermes can no longer pick up another profile's
  token. Exceptions return an empty secret (fail closed). (The docstring still
  says the process environment is used when the scope is empty; the code does
  not do that.)
- **`record_id` is path-validated.** Model-controlled ids no longer go
  straight into URL path segments. A strict id pattern is enforced, `..` is
  rejected, and the id is percent-encoded with an empty safe set. GitHub issue
  numbers additionally accept only `^[1-9][0-9]{0,9}$`. This closes the
  `../../../other-owner/repo/issues/1` style read of another repository with
  the user's token.
- **Demo data is isolated.** The default demo data/token root is
  `plugin_data_dir("morph")/demo`, with fallbacks under the plugin data
  directory and the Hermes data directory, instead of a shared `~/.morph-demo`.

The catalog disclosure for the entry covers the rest of the trust model:
MORPH makes outbound HTTPS calls to the services the operator connects,
including `api.github.com` when a repository is connected (loopback only with
an explicit opt-in; private, link-local, reserved, and cloud-metadata targets
are refused; redirects are never followed; the address actually dialled is
validated at connect time). It stores its connection list, workspaces, pending
proposals, read cursors, and audit log in its own plugin-data directory. It
calls the host model through `ctx.llm` for interface planning with a
deterministic offline fallback, sending the model schema only — never a record
value. There is no telemetry, no shell command execution, and no
self-updating code.

## What MORPH is not

- Not a model provider and not a model-catalog entry: it adds no
  `providers:` block, no model IDs, and no routing or fallback behavior.
- Not an autonomous writer: the agent cannot approve, and MORPH does not
  self-approve.
- Not a general-purpose connector: it only offers operations with a checkable
  effect, and it works from an OpenAPI document or a GitHub repository rather
  than arbitrary proprietary APIs.

## Changelog

| Date | Change |
|---|---|
| 2026-11-11 | Catalog entry added in [PR #152243](https://github.com/NousResearch/hermes-agent/pull/152243) (`plugin-catalog/morph.yaml`, MORPH 1.0.0, pinned `1a3a8bce10d5d5b14bd3ae3cddc908199fe2f90c`); plugin repo updated with the review fixes and re-pinned to that SHA. |
| 2026-12-18 | This docs page: install → connect → goal → propose → approve → verify workflow, the seven tools, three hooks, dashboard and `/morph` CLI, the offline sandbox, the pinned SHA, and the security fixes. |

## See also

- [Plugin Catalog](plugin-catalog.md) — entries, tiers, pinning, trust model
- [Plugins](plugins.md) — the plugin system, enabling, configuration
- [Submitting to the plugin catalog](../../developer-guide/plugins/catalog-submission.md) — admission rules
- [Hermes Marketplace](https://hermesagent.com/marketplace) — browse the catalog