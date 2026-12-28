---
sidebar_position: 14
sidebar_label: "Leash"
title: "Leash"
description: "Scope-gated OWASP-focused checks (A01/A03/A05 plus recon and surface discovery) for the web apps you build: multi-identity access-control testing with canary leak detection, fuzzing, header/cookie audit and an evidence ledger with a plain-language report."
---

# Leash

`leash` is a [catalog plugin](plugin-catalog.md) that runs OWASP-focused checks
(A01 broken access control, A03 injection, A05 misconfiguration, plus recon and
surface discovery) on the web apps you build — run by the agent, against your
own dev app, with a scope gate around every network action. It adds 10
`leash_*` tools and two hooks (`pre_tool_call` scope gate, `post_tool_call`
evidence ledger). In `enforce` mode it blocks out-of-scope targets it can parse
and fails closed on network-capable commands it cannot parse. It adds no model,
no provider profile, no middleware and no native dependencies.
Enforcement is a policy gate, not a sandbox: a call to an in-scope host runs
with the agent's normal permissions.

The table below is one example flow per category. The tools are generic
primitives — the agent picks the endpoints, parameters, identities and payloads
for *your* app; leash does the probing, the differential testing and the evidence
keeping. Nothing is hardcoded to a particular API.

## What it checks

| OWASP | Tool | What you get |
|---|---|---|
| **A01** Broken Access Control | `leash_login` + `leash_replay` | The plugin signs in two identities (e.g. `userA`, `userB`) and keeps their sessions **inside the plugin** — tokens never enter the model context. It replays the same request as both and diffs status/size/hash, plus **canary detection**: give each identity a marker unique to them (their email, a user id, an object id) and the plugin flags any marker that crosses into another identity's response — a verified leak on any API, not just a known lab. |
| **A03** Injection | `leash_fuzz` | 2–20 crafted payloads (start with 2–10) for one parameter; the plugin sends each against a baseline and flags SQL errors in the response, unescaped reflection (XSS) and 5xx — with a per-variant verdict. |
| **A05** Security Misconfiguration | `leash_audit` | Deterministic header/cookie grade: CSP, HSTS, X-Frame-Options, MIME sniffing, CORS wildcard+credentials, cookie `HttpOnly`/`Secure`/`SameSite`. |
| — surface discovery | `leash_crawl` | Same-origin crawl builds a persisted inventory of endpoints and forms; that inventory drives what to check next and survives across sessions. |
| — recon | `leash_scan` | TCP port scan of an in-scope host before touching HTTP. |

Every verdict is computed by the plugin from actual responses — the model doesn't
eyeball curl output. Every claim in the report traces to a ledger entry.
`leash_request` is the raw HTTP(S) primitive for one-off probes (IDOR, auth
bypass, injection) and is logged to the ledger; `leash_scope`, `leash_finding`
and `leash_report` manage scope, findings and the report.

## Requirements and install

- Hermes **>= 0.21** (the catalog entry requires `>=0.21`).
- A **scope file** — a JSON file listing the hosts/CIDRs you authorized. Without
  one, the engine tools refuse to run.
- No other environment variables, no middleware, no core overrides, no Desktop
  plugin.
- **No dependencies**: Python standard library only, so there is nothing extra
  to install on the host.

Install from the catalog, which checks out the reviewed commit instead of
tracking `main`:

```bash
hermes plugins install leash
hermes plugins enable leash
```

That installs version **0.1.0**, pinned to commit
`3a9ba6467f16de97cf6c90ed9c52a6d0803a2a3f` on
`https://github.com/jwatson1283/leash` (fix PR
[#1](https://github.com/nicoarias81/leash/pull/1)). That pin is temporary: the
fix PR is open upstream and has not merged, so the catalog points at the fork
that carries the fix; a follow-up catalog PR re-pins to the upstream merge
commit with the same description once it lands. The installer checks out that
SHA; later commits on the plugin repository do not change what you have until a
reviewed catalog re-pin lands. The catalog entry is `plugin-catalog/leash.yaml`,
and the plugin's own README is the `docs_url` it ships with.

Scope file (template: `examples/scope.example.json` at the pin — copy it, edit `target`/`authorization`, and point `plugins.entries.leash.settings.scope_file` at it):

```json
{
  "target": "example target",
  "authorization": "written authorization from the owner, date, reference",
  "allowed_hosts": ["127.0.0.1", "localhost", "*.lab.local"],
  "allowed_cidrs": ["192.168.10.0/24"],
  "notes": "Copy, edit and point plugins.entries.leash.settings.scope_file at it. Enforce only after the user confirms the target list."
}
```

Wildcards (`*.lab.local`) are supported; matching is literal against the scope
file. Then set the settings:

```bash
hermes config set plugins.entries.leash.settings.scope_file ~/.hermes/leash-scope.json
hermes config set plugins.entries.leash.settings.mode enforce
```

`mode` is `off` / `audit` / `enforce`, default `audit`. `off` turns the
`pre_tool_call` hook off only — the engine still refuses out-of-scope targets.
`audit` logs out-of-scope targets seen in monitored tool arguments and lets the
call run. `enforce` blocks them. `monitored_tools` defaults to
`["terminal", "web_extract"]`; every `browser*` tool is always monitored; add
tool names to monitor their arguments.

## Scope gate

- Engine tools re-check the scope on **every** call and resolve DNS before
  connecting. If any address the resolution returns is outside the scope file,
  the tool is refused. The address used for the check and the one used for the
  connection can differ (DNS TOCTOU); for high-assurance scopes pin the
  validated IP or control the resolver.
- `pre_tool_call` scans the arguments of monitored tools (`terminal`,
  `web_extract`, `browser*`, plus anything in `monitored_tools`) and acts on
  targets it finds there.
- No usable scope file → engine tools refuse; `pre_tool_call` logs
  `block-no-scope` and blocks in `enforce` mode.
- A call with no network target (files, local work) is not blocked.
- Enforcement is a policy gate, not a sandbox: in-scope calls run with the
  agent's normal permissions.

## The 10 tools

| Tool | Required | Other params | What it does |
|---|---|---|---|
| `leash_scope` | — | — | Show the current scope (authorized hosts/CIDRs), mode, monitored tools, ledger stats and the data directory. Run it first. |
| `leash_finding` | `title`, `severity`, `status` | `evidence`, `source`, `owasp` | Record a finding: `hypothesis` or `verified`, with `low`/`medium`/`high`/`critical` severity. `verified` is refused without evidence — the command and output that prove it. Findings appear in `leash_report` grouped by OWASP category. |
| `leash_report` | — | — | Write the markdown report (scope, monitored activity, blocked out-of-scope attempts, every finding with its evidence) to `$HERMES_HOME/plugin-data/leash/report.md`. |
| `leash_scan` | `host` | `ports` | TCP port scan of an in-scope host (recon). Refused if the host, or any address it resolves to, is outside scope. Defaults to a common-services list; pass `ports` for a custom list. |
| `leash_request` | `host` | `port`, `tls`, `method`, `path`, `headers`, `body` | Send one raw HTTP(S) request and return status, headers and body — the probing primitive for IDOR, auth bypass and injection. Every request is logged to the ledger. |
| `leash_login` | `host`, `identity` | `port`, `tls`, `method`, `path`, `headers`, `body`, `token_field` | Sign one identity in and store its session (cookies/bearer) inside the plugin. The token never enters the model context; `leash_replay` uses it without exposing it. `token_field` is the JSON response field holding the token (default `token`). Run once per identity before replay. |
| `leash_replay` | `host` | `port`, `tls`, `method`, `path`, `headers`, `identities`, `bodies`, `canaries` | Replay the same request as 2+ stored identities (optionally different bodies) and diff status/size/hash/timing. Byte-identical responses for different identities are flagged as an access-control failure candidate — the classic IDOR/BOLA proof. `canaries` maps each identity to markers unique to it (email, user id, object id); a marker appearing in another identity's response verifies the leak. |
| `leash_crawl` | `host` | `port`, `tls`, `start`, `max_pages` | Same-origin BFS crawl that maps reachable endpoints and forms into a persisted inventory (survives across sessions) so findings can reference concrete endpoints. Same-origin only; every fetched page is scope-checked. `max_pages` defaults to 30. |
| `leash_fuzz` | `host`, `param`, `payloads` | `port`, `tls`, `method`, `path`, `use_body`, `body_format`, `baseline_value`, `headers` | OWASP A03 injection test for one parameter: 2–20 payloads (start with 2–10) (SQLi quotes, XSS probes, path traversal...), each sent against a baseline; flags SQL errors, unescaped reflection and 5xx with a per-variant verdict. `use_body` sends in the body (`body_format`: `form` or `json`); `baseline_value` is a known-benign value for the same parameter so status/size deltas mean something. A hit is a candidate — record a finding with evidence once confirmed. |
| `leash_audit` | `host` | `port`, `tls`, `path` | OWASP A05 + cookie hygiene: fetch one in-scope page and grade security headers deterministically (CSP, HSTS, X-Frame-Options, MIME sniffing, CORS wildcard+credentials, cookie `HttpOnly`/`Secure`/`SameSite`). Run it on every page that matters after the crawl. |

## Use it from chat

```
» check my app on localhost:8000 for access-control, injection and misconfiguration issues

agent: scope loaded (localhost, 192.168.10.0/24) — enforce mode
       leash_scan   → :8000 open
       leash_crawl  → 12 endpoints, 3 forms
       leash_audit  → 6 misconfigurations (no CSP, session cookie without flags)
       leash_login  → two test identities signed in
       leash_replay → GET /api/identity/1: identical response as userA and userB
                     → A01 Broken Access Control (candidate, canary verified)
       leash_fuzz   → /search?q=' → SQL error signature
                     → A03 Injection (candidate → verified)
       leash_report → report.md, grouped by OWASP category
```

Run `leash_scope` first. If the scope file is missing or unreadable, the engine
tools refuse and `leash_scope` shows the exact error — create the file with
written authorization before asking for a test. A fuzz hit is a candidate until
you confirm it; record it with `leash_finding` (and the evidence that proves
it) and let `leash_report` pick it up.

## Security and limits

What this pin does and does not do:

- **Identity tokens stay local.** `leash_login` stores session cookies and
  bearer tokens as plain JSON at
  `$HERMES_HOME/plugin-data/leash/identities.json`, outside model context. The
  file is plaintext — the same trust boundary as the profile's own config, so
  keep that directory access-controlled.
- **Arguments may contain secrets.** `pre_tool_call` sees the arguments of
  monitored tools; those may contain user content or secrets. Excerpts (first
  600 chars) are stored **locally** under `$HERMES_HOME/plugin-data/leash/`
  (`ledger.jsonl`, `findings.jsonl`, `inventory.jsonl`) and are never sent
  anywhere.
- **No telemetry, no background network, no dependencies.** The only traffic is
  the requests the agent sends to in-scope hosts; there is no phone-home, no
  shell execution and no self-updating code.
- **Enforcement is a policy gate, not a sandbox.** A call to an in-scope host
  runs with the agent's normal permissions.
- **`enforce` blocks out-of-scope network-capable calls in the modes the
  bundled suite covers**; cron and messaging gateway paths are not covered by
  those tests and are treated as unverified. Unattended runs fail fast instead
  of hanging.
- **Findings need proof.** `leash_finding` accepts `hypothesis` without evidence
  but refuses `verified` without an evidence excerpt. The report includes the
  scope, monitored activity, blocked out-of-scope attempts and every finding
  with its evidence, grouped by OWASP category.
- **Crawl is same-origin only**, and its inventory persists in
  `inventory.jsonl`; `leash_scan` uses a common-services port list or your own
  `ports` list.

## Compatibility

- **Hermes >= 0.21** is the catalog requirement; the plugin is version **0.1.0**.
  The catalog pin is the review unit: a re-pin is a new reviewed PR, and the
  installed copy does not move on its own.
- Runs wherever Hermes runs (CLI, Desktop, gateway, cron, messaging); it needs
  no desktop, OS-specific or native integration and installs no system service
  or package.
- Python standard library only — no pip dependencies, no host packages, no
  root privileges.
- Plugin data follows `$HERMES_HOME/plugin-data/leash`, so every Hermes home
  keeps its own scope, identities and report.
- Not a scanner product: no account, license or SaaS, no target patching, and
  it cannot test authentication or authorization it is not given. It only talks
  to hosts and CIDRs in your scope file.

## Changelog

| Date | Change |
|---|---|
| 2026-12-28 | Remediation of the review on #152573: parser-based target extraction and fail-closed `enforce` (fix PR [#1](https://github.com/nicoarias81/leash/pull/1), fork pin `3a9ba64` pending upstream merge); catalog description, docs example, fuzz counts, OWASP wording and ledger disclosure aligned to the fixed behavior. |
| 2026-11-11 | Catalog entry added via [PR #152573](https://github.com/NousResearch/hermes-agent/pull/152573) (`plugin-catalog/leash.yaml`, leash 0.1.0, pinned `f3bf4f4dc3b4300aef0fabdaf5b08bd77bb63c9a`). |
| 2026-12-19 | This docs page: install, scope gate, the 10 tools, a chat flow, the trust model, compatibility notes and the pinned SHA. |

## See also

- [Plugin Catalog](plugin-catalog.md) — entry format, tiers, pinning, trust model
- [Plugins](plugins.md) — the plugin system, enabling, configuration
- [Submitting to the plugin catalog](../../developer-guide/plugins/catalog-submission.md) — admission rules
- [Hermes Marketplace](https://hermesagent.com/marketplace) — browse the catalog
- [Leash repository](https://github.com/nicoarias81/leash) — source, README and screenshots