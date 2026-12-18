# Vendored undo-send at pin 10d388c951245ceeabc1101bb8ff65e75f4f6737

The catalog entry `plugin-catalog/undo-send.yaml` pins this exact commit of
<https://github.com/helenn-szn/undo-send>. The tree here is that commit, vendored
so the integration tests in `test_undo_send_pinned.py` run offline against the
same code the catalog ships.

## How it was made

From a clean clone of the upstream repo:

```
git archive 10d388c951245ceeabc1101bb8ff65e75f4f6737 \
    -- plugin.yaml __init__.py undo_send dashboard desktop LICENSE README.md \
  | tar -x -C tests/plugins/fixtures/undo-send-pin-<sha>
```

`tests/` is excluded: the plugin's own suite is verified separately, and this
directory exists to test the catalog pin. `PIN.json` records the commit and the
SHA-256 of every vendored file.

## Invariants (enforced by tests)

- every vendored file hash matches `PIN.json` — `test_vendored_files_match_pin_manifest`
- the tree still equals the upstream commit when `git` and a network are available —
  `test_vendored_tree_matches_upstream_pin` (skips when the clone is unreachable)
- the catalog entry's `sha`/`version`/capabilities match the vendored pin —
  `test_catalog_entry_validates_and_matches_pin`

To bump the pin: update the catalog `sha`, re-vendor with the command above,
regenerate `PIN.json`, and update any expected version. Do not edit vendored
files by hand — they must stay byte-identical to the pin.

License: MIT (upstream `LICENSE` included, copyright preserved).
