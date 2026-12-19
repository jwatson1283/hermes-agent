# Vendored: rich-paste v0.3.2 (pin `bb7e8902de74f7ffbfde18cb1ddbba3cb0e16568`)

Third-party MIT plugin by 郎振宁 (ZhenningLang), vendored so the Hermes agent codebase can
test its real integration points — plugin discovery, the `llm_request` middleware chain, and
the transcription import path — without a network install.

- Source: https://github.com/ZhenningLang/rich-paste (tag/release v0.3.2)
- Pin: `bb7e8902de74f7ffbfde18cb1ddbba3cb0e16568`, which is an ancestor of upstream `main`
- What is here: the release tree minus the plugin's own `tests/` (`plugin.yaml`,
  `__init__.py`, `interleave.py`, `rp_cache.py`, `dashboard/`, `desktop/plugin.js`, `LICENSE`,
  `README.md`), plus this file, `PIN.json` and `FIXTURE_SHA`. The plugin's own test tree is
  deliberately not vendored — this repo collects `tests/**` with pytest and the vendored
  copy would leave `__pycache__` behind and drift from the real suite.

`PIN.json` lists every vendored file with its SHA-256;
`test_vendored_files_match_pin_manifest` fails if any vendored file changes or a new file
appears without updating the manifest, and
`test_vendored_tree_matches_upstream_pin` (skipped offline) clones upstream and diffs the
tree against the pinned commit.
That is the guard against silent drift between the catalog pin and this copy.

## Re-vendoring

1. Extract the release snapshot at the new SHA into this directory (keep `FIXTURE_SHA`
   current): `git archive <sha> plugin.yaml __init__.py interleave.py rp_cache.py dashboard desktop LICENSE README.md | tar -x -C tests/plugins/fixtures/rich-paste-pinned`
2. Update `PINNED_SHA` in `tests/plugins/test_rich_paste_pinned.py`, the `pin_sha` in this
   file's header, and regenerate `PIN.json` (delete `__pycache__` first; the tests import
   from the tree and leave caches behind).
3. Run `pytest tests/plugins/test_rich_paste_pinned.py` — the middleware behaviour tests must
   still pass; if the plugin's semantics changed, those are the tests to update, not the
   assertions to weaken.

This directory is never enabled at startup: each test copies it into a throw-away
`HERMES_HOME/plugins/rich-paste` and enables it there, which mirrors how a user enables a
plugin from the catalog.