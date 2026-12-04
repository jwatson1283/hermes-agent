"""Unit tests for the effect ledger."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_package():
    spec = importlib.util.spec_from_file_location(
        "hermes_time_machine_ledger_tests", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["hermes_time_machine_ledger_tests"] = module
    spec.loader.exec_module(module)
    return module


pkg = _load_package()


class EffectLedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "app.py").write_text("v1", encoding="utf-8")
        os.environ["ATM_DATA_DIR"] = str(root / "data")
        pkg.guard._reset_for_tests()
        pkg.handlers.configure(
            {
                "workspace": str(self.workspace),
                "auto_checkpoint": True,
                "risk_threshold": 0.6,
                "max_snapshot_mb": 50,
                "retention": 5,
            }
        )

    def tearDown(self):
        os.environ.pop("ATM_DATA_DIR", None)
        self.tmp.cleanup()

    def _ckpt(self, label="before"):
        created = json.loads(pkg.handlers.atm_checkpoint({"label": label}))
        self.assertTrue(created["ok"])
        return created["checkpoint"]["id"]

    def test_append_marks_uncheckpointed(self):
        pkg.storage.append_jsonl(
            pkg.storage.effects_path(),
            {
                "ts": pkg.storage.now_iso(),
                "tool": "terminal",
                "session_id": "s",
                "checkpoint_id": None,
                "kind": "http_write",
                "reversible": False,
                "reason": "r",
                "evidence": "e",
            },
        )
        recs = pkg.storage.read_effects()
        self.assertEqual(len(recs), 1)
        self.assertTrue(recs[0]["uncheckpointed"])
        self.assertIsNone(recs[0]["checkpoint_id"])
        self.assertTrue(pkg.storage.check_invariants()["ok"])

    def test_append_attached_to_checkpoint(self):
        cid = self._ckpt()
        pkg.storage.append_jsonl(
            pkg.storage.effects_path(),
            {
                "ts": pkg.storage.now_iso(),
                "tool": "terminal",
                "session_id": "s",
                "checkpoint_id": cid,
                "kind": "git_push",
                "reversible": False,
                "reason": "r",
                "evidence": "e",
            },
        )
        recs = pkg.storage.read_effects()
        self.assertEqual(len(recs), 1)
        self.assertFalse(recs[0]["uncheckpointed"])
        self.assertEqual(recs[0]["checkpoint_id"], cid)

    def test_ordering_preserved(self):
        cid = self._ckpt()
        for i in range(5):
            pkg.storage.append_jsonl(
                pkg.storage.effects_path(),
                {
                    "ts": pkg.storage.now_iso(),
                    "tool": "terminal",
                    "session_id": "s",
                    "checkpoint_id": cid,
                    "kind": f"kind_{i}",
                    "reversible": True,
                    "reason": "r",
                    "evidence": str(i),
                },
            )
        recs = pkg.storage.replay()
        self.assertEqual([r["kind"] for r in recs], [f"kind_{i}" for i in range(5)])
        rev = pkg.storage.reverse()
        self.assertEqual([r["kind"] for r in rev], [f"kind_{i}" for i in range(4, -1, -1)])

    def test_query_by_checkpoint(self):
        cid1 = self._ckpt("c1")
        pkg.storage.append_jsonl(
            pkg.storage.effects_path(),
            {
                "ts": pkg.storage.now_iso(),
                "tool": "terminal",
                "session_id": "s",
                "checkpoint_id": cid1,
                "kind": "git_push",
                "reversible": False,
                "reason": "r",
                "evidence": "e",
            },
        )
        cid2 = self._ckpt("c2")
        pkg.storage.append_jsonl(
            pkg.storage.effects_path(),
            {
                "ts": pkg.storage.now_iso(),
                "tool": "terminal",
                "session_id": "s",
                "checkpoint_id": cid2,
                "kind": "http_write",
                "reversible": False,
                "reason": "r",
                "evidence": "e",
            },
        )
        q1 = pkg.storage.effects_by_checkpoint(cid1)
        self.assertEqual(len(q1), 1)
        self.assertEqual(q1[0]["kind"], "git_push")
        q2 = pkg.storage.effects_by_checkpoint(cid2)
        self.assertEqual(len(q2), 1)
        self.assertEqual(q2[0]["kind"], "http_write")

    def test_query_by_time_range(self):
        cid = self._ckpt()
        pkg.storage.append_jsonl(
            pkg.storage.effects_path(),
            {
                "ts": "2020-01-01T00:00:00+00:00",
                "tool": "terminal",
                "session_id": "s",
                "checkpoint_id": cid,
                "kind": "git_push",
                "reversible": False,
                "reason": "r",
                "evidence": "e",
            },
        )
        pkg.storage.append_jsonl(
            pkg.storage.effects_path(),
            {
                "ts": "2030-01-01T00:00:00+00:00",
                "tool": "terminal",
                "session_id": "s",
                "checkpoint_id": cid,
                "kind": "http_write",
                "reversible": False,
                "reason": "r",
                "evidence": "e",
            },
        )
        rng = pkg.storage.effects_by_time_range(start="2019-01-01T00:00:00+00:00", end="2021-01-01T00:00:00+00:00")
        self.assertEqual(len(rng), 1)
        self.assertEqual(rng[0]["kind"], "git_push")
        rng2 = pkg.storage.replay(start="2025-01-01T00:00:00+00:00")
        self.assertEqual(len(rng2), 1)
        self.assertEqual(rng2[0]["kind"], "http_write")

    def test_query_by_type(self):
        cid = self._ckpt()
        pkg.storage.append_jsonl(
            pkg.storage.effects_path(),
            {
                "ts": pkg.storage.now_iso(),
                "tool": "terminal",
                "session_id": "s",
                "checkpoint_id": cid,
                "kind": "git_push",
                "reversible": False,
                "reason": "r",
                "evidence": "e",
            },
        )
        pkg.storage.append_jsonl(
            pkg.storage.effects_path(),
            {
                "ts": pkg.storage.now_iso(),
                "tool": "terminal",
                "session_id": "s",
                "checkpoint_id": cid,
                "kind": "http_write",
                "reversible": False,
                "reason": "r",
                "evidence": "e",
            },
        )
        self.assertEqual(len(pkg.storage.effects_by_type("git_push")), 1)
        self.assertEqual(len(pkg.storage.query(effect_type="http_write")), 1)

    def test_replay_filters(self):
        cid = self._ckpt()
        pkg.storage.append_jsonl(
            pkg.storage.effects_path(),
            {
                "ts": pkg.storage.now_iso(),
                "tool": "terminal",
                "session_id": "s",
                "checkpoint_id": cid,
                "kind": "git_push",
                "reversible": False,
                "reason": "r",
                "evidence": "e",
            },
        )
        pkg.storage.append_jsonl(
            pkg.storage.effects_path(),
            {
                "ts": pkg.storage.now_iso(),
                "tool": "terminal",
                "session_id": "s",
                "checkpoint_id": None,
                "kind": "http_write",
                "reversible": False,
                "reason": "r",
                "evidence": "e",
            },
        )
        # replay by checkpoint
        self.assertEqual(len(pkg.storage.replay(checkpoint_id=cid)), 1)
        # replay uncheckpointed via query
        self.assertEqual(len(pkg.storage.query(uncheckpointed=True)), 1)
        # ledger alias
        self.assertTrue(pkg.ledger.check_invariants()["ok"])

    def test_invariant_enforcement_invalid(self):
        with self.assertRaises(ValueError):
            pkg.storage.append_jsonl(
                pkg.storage.effects_path(),
                {
                    "ts": pkg.storage.now_iso(),
                    "checkpoint_id": "not-a-checkpoint",
                    "kind": "x",
                    "reversible": True,
                    "reason": "r",
                    "evidence": "e",
                },
            )

    def test_ledger_class(self):
        ledger = pkg.ledger.EffectLedger()
        cid = self._ckpt()
        ledger.append(
            {
                "ts": pkg.storage.now_iso(),
                "tool": "terminal",
                "session_id": "s",
                "checkpoint_id": cid,
                "kind": "git_push",
                "reversible": False,
                "reason": "r",
                "evidence": "e",
            }
        )
        self.assertEqual(len(ledger.by_checkpoint(cid)), 1)
        self.assertEqual(len(ledger.by_type("git_push")), 1)
        self.assertTrue(ledger.check_invariants()["ok"])


if __name__ == "__main__":
    unittest.main()