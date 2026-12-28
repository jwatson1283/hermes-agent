"""Regression suite for issue #151654: pending batch replay through /skills approve.

Contract under test
-------------------
A staged skill write is an approval record whose payload is replayed verbatim by
``apply_skill_pending`` (see ``hermes_cli/write_approval_commands._apply_one``).  A
batch record (``{"action": "batch", "operations": [...]}``) must:

* replay through the batch applier, not through the flat per-op passthrough.  The
  reported build dropped ``"operations"`` from ``_FLAT_OP_KEYS``, so the replay looked
  like ``action="batch"`` with no operations and failed with "Skill name is required.",
  leaving the record pending and writing nothing;
* apply every operation exactly once and clear the pending record only on full success;
* roll back every touched skill and RETAIN the pending record when any op fails, so a
  corrected retry applies once and leaves no duplicate;
* be rejected safely when the envelope is malformed (missing/empty operations) instead
  of being mistaken for a flat call.

Arm map (all green on the fixed tree; each test names the tier it pins)
------------------------------------------------------------------------
  test_01..07, test_09, test_10  contract: single/multiple ops, corrected retry,
                                duplicate replay, background origin, malformed envelope
  test_08  Tier 1a  the reported bug: dropping "operations" from the flat passthrough
                    must not change replay — the applier dispatches the envelope itself
  test_11  Tier 2f  mid-batch exception skips the rollback and deletes the snapshot
  test_12  Tier 2e  no claim/lease, so two concurrent approvers both write
  test_13  Tier 1c  a failed stage returns a pending id that does not exist
  test_14  Tier 2f  a failed batch must restore the exact staged envelope (no claim
                    marker, no half-applied payload) so a retry starts from the same state
  test_15  Tier 2e  a stale claim (dead pid or expired lease) is refused, never replayed
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = os.environ.get("HERMES_AGENT_REPO", "/Users/redwarstudio/.hermes/hermes-agent")
sys.path.insert(0, REPO)

SKILL_TMPL = (
    "---\nname: {n}\ndescription: Use when probing pending batch replay. Behavior.\n---\n"
    "# Probe\nStep 1.\n"
)

# The reported build's passthrough: every flat key except "operations".  Reproduces the
# reconstruction eeb86e4b6f^ -> eeb86e4b6f (tuple gained the key) minus the key itself.
_LOSSY_FLAT_OP_KEYS = (
    "content", "category", "file_path", "file_content", "old_string", "new_string",
    "absorbed_into",
)


class PendingReplayTest(unittest.TestCase):
    def setUp(self):
        self._home = tempfile.mkdtemp(prefix="spr_")
        self._old_home = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = self._home
        os.environ["HERMES_YOLO_MODE"] = "1"
        os.makedirs(os.path.join(self._home, "skills"), exist_ok=True)
        self._write_skill("alpha", "Step 1. original\n")
        self._write_skill("beta", "Step 2. original\n")
        # Gate on for skills so a batch is staged instead of applied inline.
        with open(os.path.join(self._home, "config.yaml"), "w", encoding="utf-8") as f:
            f.write("skills:\n  write_approval: true\n")

        import importlib

        import approval.write_approval as wa
        import tools.skill_manager_tool as smt
        importlib.reload(wa)
        importlib.reload(smt)
        import hermes_cli.write_approval_commands as wac
        importlib.reload(wac)
        self.wa, self.smt, self.wac = wa, smt, wac

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._old_home
        shutil.rmtree(self._home, ignore_errors=True)

    # -- helpers -----------------------------------------------------------

    def _write_skill(self, name, body):
        path = os.path.join(self._home, "skills", name, "SKILL.md")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"---\nname: {name}\ndescription: Probe {name}.\n---\n# {name}\n{body}")

    def _read(self, name, rel="SKILL.md"):
        with open(os.path.join(self._home, "skills", name, rel), encoding="utf-8") as f:
            return f.read()

    def _pending(self):
        return self.wa.list_pending(self.wa.SKILLS)

    def _stage(self, ops):
        """Stage a batch through the public tool path; returns the pending id."""
        out = json.loads(self.smt.skill_manage(action="", name="", operations=ops))
        self.assertTrue(out.get("staged"), out)
        return out["pending_id"]

    def _approve(self, pid):
        return self.wac.handle_pending_subcommand(self.wa.SKILLS, ["approve", pid])

    def _count(self, text, needle):
        return text.count(needle)

    # -- 01: two-op batch applies once and clears the record -----------------

    def test_01_two_op_batch_applies_once_and_clears_pending(self):
        ops = [
            {"action": "patch", "name": "alpha", "old_string": "Step 1.",
             "new_string": "Step 1. PATCHED0"},
            {"action": "patch", "name": "beta", "old_string": "Step 2.",
             "new_string": "Step 2. PATCHED1"},
        ]
        pid = self._stage(ops)
        # The record must carry the full envelope — this is the payload the replay uses.
        with open(self.wa._pending_path(self.wa.SKILLS, pid), encoding="utf-8") as f:
            record = json.load(f)
        self.assertEqual(record["payload"], {"action": "batch", "operations": ops})
        self.assertEqual(record["action"], "batch")

        out = self._approve(pid)
        self.assertIn("Approved 1 skills write(s).", out, out)
        self.assertEqual(self._pending(), [])
        self.assertEqual(self._read("alpha").count("PATCHED0"), 1)
        self.assertEqual(self._read("beta").count("PATCHED1"), 1)
        # The patch replaced only the matched text, so the skill's original body stays.
        self.assertIn("original", self._read("alpha"))

    # -- 02: three-op mixed batch (create + patch + write_file) --------------

    def test_02_three_op_mixed_batch_applies_and_clears_pending(self):
        ops = [
            {"action": "create", "name": "gamma", "content": SKILL_TMPL.format(n="gamma")},
            {"action": "patch", "name": "alpha", "old_string": "Step 1.",
             "new_string": "Step 1. PATCHED"},
            {"action": "write_file", "name": "gamma", "file_path": "references/a.md",
             "file_content": "supporting"},
        ]
        pid = self._stage(ops)
        out = self._approve(pid)
        self.assertIn("Approved 1 skills write(s).", out, out)
        self.assertEqual(self._pending(), [])
        self.assertIn("Step 1. PATCHED", self._read("alpha"))
        self.assertTrue(os.path.exists(
            os.path.join(self._home, "skills", "gamma", "references", "a.md")))
        self.assertEqual(self._read("gamma", "references/a.md"), "supporting")

    # -- 03: single-op batch ------------------------------------------------

    def test_03_single_op_batch_applies_and_clears_pending(self):
        ops = [{"action": "patch", "name": "beta", "old_string": "Step 2.",
                "new_string": "Step 2. PATCHED"}]
        pid = self._stage(ops)
        out = self._approve(pid)
        self.assertIn("Approved 1 skills write(s).", out, out)
        self.assertEqual(self._pending(), [])
        self.assertEqual(self._read("beta").count("PATCHED"), 1)

    # -- 04: background-origin record keeps its origin through the replay ----

    def test_04_background_origin_record_applies_and_clears_pending(self):
        ops = [{"action": "patch", "name": "alpha", "old_string": "Step 1.",
                "new_string": "Step 1. PATCHED"}]
        with patch.object(self.wa, "current_origin", return_value="background_review"):
            pid = self._stage(ops)
        # The origin must survive into the replay, not be forced to foreground.
        out = self._approve(pid)
        self.assertIn("Approved 1 skills write(s).", out, out)
        self.assertEqual(self._pending(), [])
        self.assertEqual(self._read("alpha").count("PATCHED"), 1)

    # -- 05: empty batch is rejected and stages nothing ----------------------

    def test_05_empty_batch_is_rejected_and_stages_nothing(self):
        before = self._read("alpha")
        out = json.loads(self.smt.skill_manage(action="", name="", operations=[]))
        self.assertFalse(out.get("success"))
        self.assertIn("non-empty array", out.get("error", ""))
        self.assertEqual(self._pending(), [])
        self.assertEqual(self._read("alpha"), before)

    # -- 06: malformed envelope is rejected without writing ------------------

    def test_06_batch_envelope_without_operations_is_rejected_without_writes(self):
        before = self._read("alpha")
        out = json.loads(self.smt.apply_skill_pending(
            {"action": "batch", "name": "alpha", "operations": None}))
        self.assertFalse(out.get("success"), out)
        self.assertEqual(self._read("alpha"), before)
        self.assertEqual(self._pending(), [])

    # -- 07: duplicate approve after success is a no-op ----------------------

    def test_07_duplicate_approve_after_success_is_a_noop(self):
        ops = [{"action": "patch", "name": "alpha", "old_string": "Step 1.",
                "new_string": "Step 1. PATCHED"}]
        pid = self._stage(ops)
        self.assertIn("Approved 1 skills write(s).", self._approve(pid))
        before = self._read("alpha")
        again = self._approve(pid)
        self.assertIn("No pending", again, again)
        self.assertEqual(self._read("alpha"), before)
        self.assertEqual(self._pending(), [])

    # -- 08: the reported bug -- lossy flat passthrough must not break replay -

    def test_08_lossy_flat_envelope_still_applies(self):
        """Reported #151654: with "operations" missing from the flat passthrough, the
        replay of a staged batch failed with 'Skill name is required.' and left the
        record pending.  The applier must replay the batch envelope itself, so dropping
        the key from the passthrough must be harmless — both on the direct applier and
        through /skills approve."""
        ops = [
            {"action": "patch", "name": "alpha", "old_string": "Step 1.",
             "new_string": "Step 1. PATCHED0"},
            {"action": "patch", "name": "beta", "old_string": "Step 2.",
             "new_string": "Step 2. PATCHED1"},
        ]
        pid = self._stage(ops)
        with patch.object(self.smt, "_FLAT_OP_KEYS", _LOSSY_FLAT_OP_KEYS):
            rec = self.wa.get_pending(self.wa.SKILLS, pid)
            self.assertIsNotNone(rec, "the staged batch should be pending")
            out = json.loads(self.smt.apply_skill_pending(rec["payload"], origin="foreground",
                                                        pending_id=pid))
        self.assertTrue(out.get("success"), out)
        self.assertEqual(out.get("operations_applied"), 2, out)
        self.assertEqual(self._pending(), [])
        self.assertEqual(self._read("alpha").count("PATCHED0"), 1)
        self.assertEqual(self._read("beta").count("PATCHED1"), 1)

        # The reported command path: a second batch approved through /skills approve
        # while the lossy tuple is in place must still apply it once.
        ops2 = [
            {"action": "patch", "name": "alpha", "old_string": "Step 1. PATCHED0",
             "new_string": "Step 1. PATCHED0 AGAIN"},
            {"action": "patch", "name": "beta", "old_string": "Step 2. PATCHED1",
             "new_string": "Step 2. PATCHED1 AGAIN"},
        ]
        pid2 = self._stage(ops2)
        with patch.object(self.smt, "_FLAT_OP_KEYS", _LOSSY_FLAT_OP_KEYS):
            out2 = self._approve(pid2)
        self.assertIn("Approved 1 skills write(s).", out2, out2)
        self.assertEqual(self._pending(), [])
        self.assertEqual(self._read("alpha").count("PATCHED0 AGAIN"), 1)
        self.assertEqual(self._read("beta").count("PATCHED1 AGAIN"), 1)

    # -- 09: partial failure rolls back everything touched and keeps the record

    def test_09_partial_failure_rolls_back_and_keeps_pending(self):
        ops = [
            {"action": "patch", "name": "alpha", "old_string": "Step 1.",
             "new_string": "Step 1. PATCHED0"},
            {"action": "patch", "name": "beta", "old_string": "Step 2. NEVER HERE",
             "new_string": "Step 2. PATCHED1"},
        ]
        pid = self._stage(ops)
        out = self._approve(pid)
        self.assertIn("Failed:", out, out)
        self.assertIn("batch aborted", out, out)
        # The failing batch record is NOT discarded: the operator must be able to
        # correct and re-issue, and nothing is half-applied.
        self.assertEqual(len(self._pending()), 1)
        self.assertEqual(self._pending()[0]["id"], pid)
        self.assertEqual(self._read("alpha"), "---\nname: alpha\ndescription: Probe alpha.\n---\n# alpha\nStep 1. original\n")
        self.assertEqual(self._read("beta"), "---\nname: beta\ndescription: Probe beta.\n---\n# beta\nStep 2. original\n")

    # -- 10: consistency after failure -- corrected retry applies once -------

    def test_10_corrected_retry_after_failure_applies_once(self):
        bad = [
            {"action": "patch", "name": "alpha", "old_string": "Step 1.",
             "new_string": "Step 1. PATCHED0"},
            {"action": "patch", "name": "beta", "old_string": "Step 2. NEVER HERE",
             "new_string": "Step 2. PATCHED1"},
        ]
        pid = self._stage(bad)
        self.assertIn("Failed:", self._approve(pid))
        # Operator rejects the stale record and issues a corrected one.
        self.wa.discard_pending(self.wa.SKILLS, pid)
        good = [
            {"action": "patch", "name": "alpha", "old_string": "Step 1.",
             "new_string": "Step 1. PATCHED0"},
            {"action": "patch", "name": "beta", "old_string": "Step 2.",
             "new_string": "Step 2. PATCHED1"},
        ]
        pid2 = self._stage(good)
        out = self._approve(pid2)
        self.assertIn("Approved 1 skills write(s).", out, out)
        self.assertEqual(self._pending(), [])
        # No duplicates from the failed attempt: each marker appears once, and the
        # rejected op's text never landed.
        self.assertEqual(self._read("alpha").count("PATCHED0"), 1)
        self.assertEqual(self._read("beta").count("PATCHED1"), 1)
        self.assertNotIn("NEVER HERE", self._read("beta"))

    # -- 11: mid-batch exception must roll back and retain the record ---------

    def test_11_mid_batch_exception_rolls_back_and_retains_record(self):
        """Tier 2f (ROOT_CAUSE_151654.md §5).  An exception inside the batch loop is not
        routed through the rollback path at HEAD, so op0 stays applied and the snapshot
        is deleted; a retry then double-applies op0."""
        ops = [
            {"action": "patch", "name": "alpha", "old_string": "Step 1.",
             "new_string": "Step 1. PATCHED0"},
            {"action": "patch", "name": "beta", "old_string": "Step 2.",
             "new_string": "Step 2. PATCHED1"},
        ]
        pid = self._stage(ops)
        calls = {"n": 0}
        real_patch = self.smt._patch_skill

        def flaky(name, old_string, new_string, file_path=None, replace_all=False):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("injected mid-batch failure")
            return real_patch(name, old_string, new_string, file_path=file_path,
                              replace_all=replace_all)

        with patch.object(self.smt, "_patch_skill", flaky):
            out = self._approve(pid)
        self.assertIn("Failed:", out, out)
        # op0 must be rolled back, not left applied.
        self.assertNotIn("PATCHED0", self._read("alpha"), self._read("alpha"))
        self.assertEqual(self._read("beta"), "---\nname: beta\ndescription: Probe beta.\n---\n# beta\nStep 2. original\n")
        # The record is retained so the operator can retry the whole batch.
        self.assertEqual([r["id"] for r in self._pending()], [pid])

    # -- 12: concurrent approvers must not double-apply ----------------------

    def test_12_concurrent_approvers_apply_once(self):
        """Tier 2e.  Both approvers read the same record before either applies; without
        a claim/lease both write and both discard, duplicating the patch."""
        ops = [
            {"action": "patch", "name": "alpha", "old_string": "Step 1.",
             "new_string": "Step 1. PATCHED0"},
            {"action": "patch", "name": "beta", "old_string": "Step 2.",
             "new_string": "Step 2. PATCHED1"},
        ]
        pid = self._stage(ops)
        barrier = threading.Barrier(2, timeout=3)
        real_get = self.wa.get_pending

        def gated_get(subsystem, pending_id):
            rec = real_get(subsystem, pending_id)
            try:
                barrier.wait()  # both hold the same record before either applies
            except threading.BrokenBarrierError:
                pass  # a claim may have removed it before the loser looked
            return rec

        results = {}

        def approver(tag):
            try:
                results[tag] = self._approve(pid)
            except Exception as e:
                results[tag] = f"EXC {type(e).__name__}: {e}"

        with patch.object(self.wa, "get_pending", gated_get):
            threads = [threading.Thread(target=approver, args=(f"T{i}",)) for i in range(2)]
            [t.start() for t in threads]
            [t.join() for t in threads]

        self.assertEqual(self._pending(), [], self._pending())
        alpha, beta = self._read("alpha"), self._read("beta")
        self.assertEqual(alpha.count("PATCHED0"), 1, alpha)
        self.assertEqual(beta.count("PATCHED1"), 1, beta)
        # Every approver must report a terminal outcome, not a crash.
        for tag, text in results.items():
            self.assertNotIn("EXC", text, (tag, text))

    # -- 13: a failed stage must not hand back an id that does not exist ------

    def test_13_stage_disk_failure_does_not_return_a_phantom_pending_id(self):
        """Tier 1c.  ``stage_write`` is best-effort: on disk failure it logs and still
        returns a record, so the tool reports a pending id that no longer exists."""
        ops = [{"action": "patch", "name": "alpha", "old_string": "Step 1.",
                "new_string": "Step 1. PATCHED"}]

        def boom(*args, **kwargs):
            raise OSError(28, "No space left on device")

        with patch.object(self.wa, "atomic_json_write", boom):
            out = json.loads(self.smt.skill_manage(action="", name="", operations=ops))

        self.assertFalse(out.get("staged"), out)
        self.assertEqual(self._pending(), [])
        pid = out.get("pending_id")
        if pid:
            # A returned id must resolve, or it is a phantom the CLI would send the
            # user to /skills approve and fail on.
            self.assertIsNotNone(self.wa.get_pending(self.wa.SKILLS, pid), out)


# -- 14: a failed batch leaves the exact staged envelope, nothing partial ------

    def test_14_failed_batch_leaves_the_staged_envelope_and_no_claim(self):
        """Tier 2f/record: after a rollback the pending record must be the staged
        envelope again — no ``_claim`` marker, no replayed keys, no half-applied
        payload — so a corrected retry applies exactly once."""
        ops = [
            {"action": "patch", "name": "alpha", "old_string": "Step 1.",
             "new_string": "Step 1. PATCHED0"},
            {"action": "patch", "name": "beta", "old_string": "Step 2. NEVER HERE",
             "new_string": "Step 2. PATCHED1"},
        ]
        pid = self._stage(ops)
        out = self._approve(pid)
        self.assertIn("Failed:", out, out)

        self.assertEqual(len(self._pending()), 1)
        rec = self._pending()[0]
        self.assertEqual(rec["id"], pid)
        self.assertEqual(rec["payload"], {"action": "batch", "operations": ops})
        self.assertNotIn("_claim", rec)
        # No claim marker or partial record left in the pending store.
        pending_dir = Path(self._home, "pending", self.wa.SKILLS)
        self.assertEqual(sorted(p.name for p in pending_dir.iterdir()), [f"{pid}.json"],
                         sorted(p.name for p in pending_dir.iterdir()))
        # And the skills are exactly as before the attempt.
        self.assertEqual(self._read("alpha"), "---\nname: alpha\ndescription: Probe alpha.\n---\n# alpha\nStep 1. original\n")
        self.assertEqual(self._read("beta"), "---\nname: beta\ndescription: Probe beta.\n---\n# beta\nStep 2. original\n")

    # -- 15: a stale claim is refused, never replayed ---------------------------

    def test_15_stale_claim_is_refused_without_replaying(self):
        """Tier 2e: a claim left by a process that is gone (dead pid) or whose lease
        expired may hide a partial apply, so replaying it would duplicate work.
        Refuse and say so instead of replaying."""
        ops = [{"action": "patch", "name": "alpha", "old_string": "Step 1.",
                "new_string": "Step 1. PATCHED"}]
        pid = self._stage(ops)
        rec = self.wa.get_pending(self.wa.SKILLS, pid)
        self.assertIsNotNone(rec)

        # A pid that no longer exists must not be treated as live.
        with patch("os.kill", side_effect=ProcessLookupError):
            self.assertFalse(self.wa._claim_is_live(
                {"pid": 12345, "started_at": time.time()}), "dead pid must not be live")

        # Simulate the crash: the record moved to .applying with an expired lease and
        # the live json removed.
        applying = Path(self._home, "pending", self.wa.SKILLS, f"{pid}.json.applying")
        if rec is None:
            self.fail("the staged batch should be pending")
        record = dict(rec)
        record["_claim"] = {"owner": "crashed-process", "pid": os.getpid(),
                            "started_at": time.time() - 10_000}  # older than the lease
        self.wa.atomic_json_write(applying, record)
        Path(self._home, "pending", self.wa.SKILLS, f"{pid}.json").unlink()

        out = self._approve(pid)
        self.assertIn("uncertain state", out, out)
        self.assertIn("Nothing was applied by this command.", out, out)
        # Nothing was applied and the record is still held (claimed), not replayed.
        self.assertEqual(self._read("alpha"), "---\nname: alpha\ndescription: Probe alpha.\n---\n# alpha\nStep 1. original\n")
        self.assertTrue(applying.exists(), "an uncertain record must not be silently discarded")
        self.assertIsNotNone(self.wa.get_pending_or_uncertain(self.wa.SKILLS, pid))
        # Reject must not silently discard an uncertain record either.
        rejected = self.wac.handle_pending_subcommand(self.wa.SKILLS, ["reject", pid]) or ""
        self.assertIn("Refusing to reject", rejected, rejected)
        self.assertTrue(applying.exists(), "a refused reject must leave the record in place")


if __name__ == "__main__":
    unittest.main()