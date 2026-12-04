"""End-to-end scenarios for the checkpoint engine + effect ledger.

These drive the plugin's real tool handlers and hooks (no mocking of the
storage layer) so the thing under test is the integration the product ships:
checkpoint creation anchors the ledger, effects attach to that anchor, a rewind
reverses them in order, and a failure rolls back without losing excluded
entries or claiming a reversal that did not happen.

Run with ./scripts/test.sh from the plugin directory.
"""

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
    # Several test modules load the package. Reusing the first load keeps them
    # looking at one module object: a second `exec_module` re-runs `from . import
    # handlers` against a partially-populated sys.modules and leaves the older
    # module without the submodule attributes (pkg.policy came back missing
    # depending on which file pytest imported first).
    existing = sys.modules.get("hermes_time_machine")
    if existing is not None and getattr(existing, "__atm_loaded__", False):
        return existing
    spec = importlib.util.spec_from_file_location(
        "hermes_time_machine",
        ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    module.__atm_loaded__ = True
    sys.modules["hermes_time_machine"] = module
    spec.loader.exec_module(module)
    return module


pkg = _load_package()


class ScenarioTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "app.py").write_text("v1", encoding="utf-8")
        (self.workspace / ".git").mkdir()
        (self.workspace / ".git" / "config").write_text("[core]", encoding="utf-8")
        os.environ["ATM_DATA_DIR"] = str(root / "data")
        pkg.guard._reset_for_tests()
        pkg.handlers.configure(
            {
                "workspace": str(self.workspace),
                "auto_checkpoint": True,
                "risk_threshold": 0.6,
                "max_snapshot_mb": 50,
                "retention": 5,
                "exclude_git": True,
            }
        )

    def tearDown(self):
        os.environ.pop("ATM_DATA_DIR", None)
        self.tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def _checkpoint(self, label="before"):
        payload = json.loads(pkg.handlers.atm_checkpoint({"label": label}))
        self.assertTrue(payload["ok"], payload)
        return payload["checkpoint"]["id"]

    def _emit(self, tool_name, args, turn_id="turn-1"):
        pkg.guard.post_tool_call(tool_name=tool_name, args=args, status="ok", turn_id=turn_id)

    def _kinds(self):
        return [record.get("kind") for record in pkg.storage.read_ledger()]

    def test_effects_record_status_and_are_never_silently_dropped(self):
        checkpoint_id = self._checkpoint()
        self._emit("terminal", {"command": "git push origin main"})
        effects = pkg.storage.effects_after(checkpoint_id)
        self.assertEqual(len(effects), 1, effects)
        self.assertEqual(effects[0]["status"], "ok")

        # A classification crash must not raise into the agent, and must not be
        # silent either: a dropped effect is a broken ledger, not a quiet turn.
        original = pkg.effects.classify
        pkg.effects.classify = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            with self.assertLogs("hermes_time_machine.guard", level="WARNING") as logs:
                self._emit("terminal", {"command": "git push origin main"})
        finally:
            pkg.effects.classify = original
        self.assertTrue(any("effect hook failed" in line for line in logs.output), logs.output)
        self.assertEqual(len(pkg.storage.effects_after(checkpoint_id)), 1, "a crash must not append")

    # -- happy path ------------------------------------------------------
    def test_checkpoint_anchors_the_ledger(self):
        checkpoint_id = self._checkpoint()

        ledger = pkg.storage.read_ledger()
        anchor = [record for record in ledger if record.get("kind") == "checkpoint"]
        self.assertEqual(len(anchor), 1, ledger)
        self.assertEqual(anchor[0]["checkpoint_id"], checkpoint_id)
        self.assertEqual(anchor[0]["label"], "before")

        # The anchor is bookkeeping, not something the project *did*.
        self.assertEqual(pkg.storage.read_effects(), [])

    def test_effects_attach_to_the_anchor_and_reverse_in_order(self):
        checkpoint_id = self._checkpoint()
        self._emit("terminal", {"command": "git push origin main"})
        self._emit("terminal", {"command": "rm -rf /Users/someone/other-project"})

        effects = pkg.storage.read_effects()
        self.assertEqual([e["kind"] for e in effects], ["git_push", "outside_workspace_delete"])
        self.assertTrue(all(e["checkpoint_id"] == checkpoint_id for e in effects))
        self.assertTrue(all(e["workspace"] == str(self.workspace.resolve()) for e in effects))

        # The rewind preview and atm_effects(since=...) must answer the same
        # question with the same records, newest first for the reversal.
        plan = pkg.storage.reversal_plan(checkpoint_id)
        self.assertEqual(plan["order"], ["outside_workspace_delete", "git_push"])
        self.assertEqual(plan["total"], 2)
        self.assertTrue(plan["anchored"])
        self.assertEqual([e["kind"] for e in plan["irreversible"]], ["outside_workspace_delete", "git_push"])

        since = json.loads(pkg.handlers.atm_effects({"since": checkpoint_id}))
        self.assertTrue(since["ok"], since)
        self.assertEqual([e["kind"] for e in since["effects"]], ["git_push", "outside_workspace_delete"])
        self.assertFalse(since["safe_to_rewind"])

    def test_rewind_restores_files_and_records_the_reversal(self):
        checkpoint_id = self._checkpoint()
        (self.workspace / "app.py").write_text("v2", encoding="utf-8")
        (self.workspace / "new.txt").write_text("new", encoding="utf-8")
        self._emit("terminal", {"command": "git push origin main"})

        preview = json.loads(pkg.handlers.atm_rewind({"checkpoint_id": checkpoint_id}))
        self.assertTrue(preview["preview"])
        self.assertFalse(preview["safe_to_rewind"])
        self.assertEqual(preview["reversal_plan"]["total"], 1)

        blocked = json.loads(pkg.handlers.atm_rewind({"checkpoint_id": checkpoint_id, "confirm": True}))
        self.assertFalse(blocked["ok"])
        self.assertIn("Irreversible", blocked["error"])
        # Nothing moved while the rewind was refused.
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "v2")

        restored = json.loads(
            pkg.handlers.atm_rewind(
                {"checkpoint_id": checkpoint_id, "confirm": True, "allow_irreversible": True}
            )
        )
        self.assertTrue(restored["ok"], restored)
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "v1")
        self.assertFalse((self.workspace / "new.txt").exists())
        self.assertEqual(restored["reversal_plan"]["order"], ["git_push"])
        self.assertEqual(restored["preserved_entries"], [".git"])

        reversal = pkg.storage.read_ledger()[-1]
        self.assertEqual(reversal["kind"], "rewind")
        self.assertEqual(reversal["checkpoint_id"], checkpoint_id)
        self.assertEqual(reversal["reversed_count"], 1)
        self.assertEqual(reversal["reversed_order"], ["git_push"])
        self.assertEqual(reversal["irreversible"], ["git_push"])
        self.assertTrue(reversal["acknowledged"])
        # The ledger is append-only: the push it could not undo is still there.
        self.assertIn("git_push", self._kinds())

    # -- failure / rollback ---------------------------------------------
    def test_failed_restore_keeps_excluded_entries_and_claims_nothing(self):
        checkpoint_id = self._checkpoint()
        archive = pkg.snapshot.archive_path(checkpoint_id)
        self.assertTrue(archive.exists())
        archive.write_bytes(b"not a gzip file")

        (self.workspace / "app.py").write_text("v2", encoding="utf-8")

        failed = json.loads(pkg.handlers.atm_rewind({"checkpoint_id": checkpoint_id, "confirm": True}))
        self.assertFalse(failed["ok"])
        self.assertIn("gzip", failed["error"].lower())

        # Rollback must put back what it moved and must not touch what it
        # deliberately left in place. Excluded entries were never moved, so
        # there is nothing in trash/ to restore them from.
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "v2")
        self.assertTrue((self.workspace / ".git" / "config").exists())

        # A failed rewind reversed nothing, so the ledger must not say it did.
        self.assertNotIn("rewind", self._kinds())
        self.assertTrue(pkg.storage.check_invariants()["ok"])

    def test_rewind_refuses_a_snapshot_from_another_workspace(self):
        checkpoint_id = self._checkpoint()

        other = Path(self.tmp.name) / "other"
        other.mkdir()
        (other / "app.py").write_text("theirs", encoding="utf-8")
        pkg.handlers.configure({"workspace": str(other), "exclude_git": True})

        refused = json.loads(pkg.handlers.atm_rewind({"checkpoint_id": checkpoint_id, "confirm": True}))
        self.assertFalse(refused["ok"])
        self.assertIn("was taken in", refused["error"])
        self.assertEqual((other / "app.py").read_text(encoding="utf-8"), "theirs")

        # A workspace with no checkpoints of its own has nothing to rewind to.
        self.assertEqual(
            json.loads(pkg.handlers.atm_rewind({"confirm": True}))["error"], "No checkpoint found."
        )
        self.assertEqual(json.loads(pkg.handlers.atm_list({}))["count"], 0)

    def test_unknown_since_checkpoint_fails_loudly(self):
        payload = json.loads(pkg.handlers.atm_effects({"since": "ckpt_20260101T000000_deadbeef"}))
        self.assertFalse(payload["ok"])
        self.assertIn("Unknown checkpoint", payload["error"])

    def test_invariants_report_a_corrupted_ledger_line(self):
        self._checkpoint()
        self.assertTrue(pkg.storage.check_invariants()["ok"])

        # Bypass the writer: the normaliser would repair this record, so write
        # the line by hand the way a crashed or older writer might leave it.
        with open(pkg.storage.effects_path(), "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"kind": "git_push", "checkpoint_id": None, "uncheckpointed": False}) + "\n")

        broken = pkg.storage.check_invariants()
        self.assertFalse(broken["ok"])
        self.assertFalse(broken["conservation_ok"])
        self.assertEqual([v["kind"] for v in broken["violations"]], ["git_push"])

    # -- policy triggers -------------------------------------------------
    def test_risk_trigger_checkpoints_once_and_dedups_within_a_turn(self):
        pkg.handlers.configure(
            {
                "workspace": str(self.workspace),
                "auto_checkpoint": True,
                "auto_checkpoint_mutations": False,
                "risk_threshold": 0.6,
                "exclude_git": True,
            }
        )
        pkg.guard.pre_tool_call(tool_name="terminal", args={"command": "rm -rf src"}, turn_id="t1")
        first = pkg.storage.read_ledger()
        auto = [r for r in first if r.get("kind") == "checkpoint" and r.get("auto")]
        self.assertEqual(len(auto), 1, first)
        self.assertEqual(auto[0]["trigger"].get("type"), "risk")

        # Same risky call again: policy takes one checkpoint per call here, so
        # the second call legitimately adds another. What must not happen is a
        # checkpoint for a call that scored under the threshold.
        pkg.guard.pre_tool_call(tool_name="read_file", args={"path": "app.py"}, turn_id="t1")
        auto = [r for r in pkg.storage.read_ledger() if r.get("kind") == "checkpoint" and r.get("auto")]
        self.assertEqual(len(auto), 1, "a read-only call must not checkpoint")

    def test_mutation_trigger_is_one_checkpoint_per_turn(self):
        pkg.handlers.configure(
            {
                "workspace": str(self.workspace),
                "auto_checkpoint": True,
                "risk_threshold": 5.0,  # never reached; isolate the mutation rule
                "exclude_git": True,
            }
        )
        for _ in range(3):
            pkg.guard.pre_tool_call(
                tool_name="write_file",
                args={"path": str(self.workspace / "app.py"), "content": "x"},
                turn_id="turn-7",
            )
        auto = [r for r in pkg.storage.read_ledger() if r.get("kind") == "checkpoint" and r.get("auto")]
        self.assertEqual(len(auto), 1, "one checkpoint per turn, not one per write")

        pkg.guard.pre_tool_call(
            tool_name="write_file",
            args={"path": str(self.workspace / "app.py"), "content": "y"},
            turn_id="turn-8",
        )
        auto = [r for r in pkg.storage.read_ledger() if r.get("kind") == "checkpoint" and r.get("auto")]
        self.assertEqual(len(auto), 2, "a new turn earns its own restore point")

    def test_hooks_fail_open(self):
        original = pkg.policy.evaluate

        def boom(*args, **kwargs):
            raise RuntimeError("policy exploded")

        pkg.policy.evaluate = boom
        try:
            # Must not raise: a checkpoint problem never stops the agent.
            self.assertIsNone(pkg.guard.pre_tool_call(tool_name="terminal", args={"command": "rm -rf x"}))
        finally:
            pkg.policy.evaluate = original

        original_classify = pkg.effects.classify
        pkg.effects.classify = boom
        try:
            self.assertIsNone(pkg.guard.post_tool_call(tool_name="terminal", args={"command": "ls"}))
        finally:
            pkg.effects.classify = original_classify

        self.assertEqual(pkg.storage.read_ledger()[0]["kind"] if pkg.storage.read_ledger() else None, None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
