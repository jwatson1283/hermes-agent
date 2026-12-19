# Vendored hermes-phone-use at pin a2fc998c4a23351d8659654d8db3338a05a8b349

The catalog entry `plugin-catalog/hermes-phone-use.yaml` (merged via PR #152379) pins this exact
commit of <https://github.com/brucexu-eth/hermes-phone-use>. The tree here is that commit, vendored
so the tests in `test_phone_use_pinned.py` run offline against the same code the catalog ships.

## How it was made

From a clone of the upstream repo:

```
git archive a2fc998c4a23351d8659654d8db3338a05a8b349 \
  | tar -x -C tests/plugins/fixtures/phone-use-pin-a2fc998c4a23351d8659654d8db3338a05a8b349
```

The archive is the full upstream tree, including the plugin's own `tests/test_plugin.py`; every file
is hashed in `PIN.json`. `PIN.json`, `VENDORED.md` and `conftest.py` are harness files, not upstream
files. `conftest.py` only tells pytest to ignore the vendored upstream test inside the repo's sandboxed
suite (the repo's per-test `HERMES_HOME` sandbox creates `<tmp>/hermes_test`, which breaks that test's
`tmp_path` assertion); `test_vendored_upstream_suite_passes` copies the tree and deletes it before
running the suite in isolation, where all 10 tests pass.

## Invariants (enforced by tests)

- every vendored file hash matches `PIN.json` — `test_vendored_files_match_pin_manifest`
- the tree still equals the upstream commit — `test_vendored_tree_matches_upstream_pin`,
  which downloads the exact-SHA GitHub archive (no git clone) and skips when the network
  fence blocks it
- catalog parsing/schema/duplicates — `tests/hermes_cli/test_plugin_catalog_phone_use.py`
  (entry parses, validates, loads in the runtime catalog, unique names, single pin)
- the catalog entry's `sha`/`version`/capabilities match the vendored pin — `test_catalog_entry_validates_and_matches_pin`
- the catalog entry passes the full plugin admission with 16/16 checks and no warnings —
  `test_catalog_entry_passes_full_plugin_admission`
- the admission rejects a vendored tree that registers an undeclared tool — `test_admission_rejects_undeclared_tool`
- the vendored plugin's own suite passes — `test_vendored_upstream_suite_passes`

To bump the pin: update the catalog `sha`, re-vendor with the command above, regenerate `PIN.json`
(sorted keys, SHA-256 per file, harness files excluded), and update any expected version. Do not edit
vendored files by hand — they must stay byte-identical to the pin.

License: MIT (upstream `LICENSE` included, copyright preserved).
