"""Durable storage helpers.

State lives outside the install tree so `hermes plugins update` and
`hermes plugins remove` never delete a user's checkpoints.
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone, UTC
from pathlib import Path

PLUGIN_NAME = "hermes-time-machine"
_LOCK = threading.RLock()

_CHECKPOINT_ID_RE = re.compile(r"^ckpt_[0-9]{8}T[0-9]{6}_[0-9a-f]{8}$")

# Ledger records that describe ledger structure rather than a tool effect.
# They are written to the same append-only file so that "everything after
# checkpoint C" is a positional fact, not a timestamp guess, but they are
# hidden from effect queries: `effects_by_checkpoint(C)` must keep meaning
# "effects that happened under C", not "the boundary marker for C".
CONTROL_KINDS = frozenset({"checkpoint", "rewind"})



def _hermes_home() -> Path:
    override = os.environ.get("HERMES_HOME")
    if override:
        return Path(override).expanduser()
    try:
        from hermes_cli.config import get_hermes_home  # type: ignore

        return Path(get_hermes_home())
    except Exception:
        return Path.home() / ".hermes"


def data_dir() -> Path:
    override = os.environ.get("ATM_DATA_DIR")
    if override:
        root = Path(override).expanduser()
    else:
        try:
            from plugins.plugin_storage import plugin_data_dir  # type: ignore

            root = Path(plugin_data_dir(PLUGIN_NAME))
        except Exception:
            root = _hermes_home() / "plugin-data" / PLUGIN_NAME
    root.mkdir(parents=True, exist_ok=True)
    return root


def checkpoints_dir() -> Path:
    path = data_dir() / "checkpoints"
    path.mkdir(parents=True, exist_ok=True)
    return path


def trash_dir() -> Path:
    path = data_dir() / "trash"
    path.mkdir(parents=True, exist_ok=True)
    return path


def journal_path() -> Path:
    return data_dir() / "journal.jsonl"


def effects_path() -> Path:
    return data_dir() / "effects.jsonl"


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def new_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    return f"ckpt_{stamp}_{uuid.uuid4().hex[:8]}"


def _is_effects_path(path: Path) -> bool:
    try:
        return Path(path).resolve() == effects_path().resolve()
    except Exception:
        return Path(path).name == "effects.jsonl"


def _normalize_effect_record(record: dict) -> dict:
    rec = dict(record)
    if "ts" not in rec or rec.get("ts") is None:
        rec["ts"] = now_iso()

    checkpoint_id = rec.get("checkpoint_id", None)
    if "checkpoint_id" not in rec:
        rec["checkpoint_id"] = None
        checkpoint_id = None

    if checkpoint_id is not None:
        if not isinstance(checkpoint_id, str) or not _CHECKPOINT_ID_RE.fullmatch(checkpoint_id):
            raise ValueError(f"invalid checkpoint_id: {checkpoint_id!r}")
        rec["uncheckpointed"] = False
        rec.setdefault("uncheckpointed_reason", None)
    else:
        rec["uncheckpointed"] = True
        rec.setdefault("uncheckpointed_reason", "pre-first-checkpoint")

    rec.setdefault("seq", None)
    return rec


def append_jsonl(path: Path, record: dict) -> None:
    if _is_effects_path(path):
        record = _normalize_effect_record(record)
    line = json.dumps(record, ensure_ascii=False, default=str)
    with _LOCK:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def read_jsonl(path: Path, limit: int | None = None) -> list[dict]:
    if not path.exists():
        return []
    records: list[dict] = []
    with _LOCK:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    if limit is not None:
        return records[-limit:]
    return records


def read_ledger(limit: int | None = None) -> list[dict]:
    """Every record in the append-only ledger, including control records."""
    return read_jsonl(effects_path(), limit=limit)


def read_effects(limit: int | None = None) -> list[dict]:
    """Ledger records that describe a tool effect (control records excluded)."""
    records = [r for r in read_jsonl(effects_path()) if r.get("kind") not in CONTROL_KINDS]
    if limit is not None:
        return records[-limit:]
    return records



def _record_matches_type(record: dict, kind: str) -> bool:
    if record.get("kind") == kind:
        return True
    for eff in record.get("effects") or []:
        if isinstance(eff, dict) and eff.get("kind") == kind:
            return True
    return False


def effects_by_checkpoint(checkpoint_id: str) -> list[dict]:
    return [r for r in read_effects() if r.get("checkpoint_id") == checkpoint_id]


def effects_by_time_range(
    start: str | None = None,
    end: str | None = None,
    *,
    inclusive: bool = True,
) -> list[dict]:
    out = []
    for r in read_effects():
        ts = r.get("ts", "")
        if start is not None:
            if inclusive and not (ts >= start):
                continue
            if (not inclusive) and not (ts > start):
                continue
        if end is not None:
            if inclusive and not (ts <= end):
                continue
            if (not inclusive) and not (ts < end):
                continue
        out.append(r)
    return out


def effects_by_type(kind: str) -> list[dict]:
    return [r for r in read_effects() if _record_matches_type(r, kind)]


def effects_uncheckpointed() -> list[dict]:
    return [r for r in read_effects() if r.get("uncheckpointed") is True or r.get("checkpoint_id") is None]


def replay(
    *,
    checkpoint_id: str | None = None,
    kind: str | None = None,
    start: str | None = None,
    end: str | None = None,
) -> list[dict]:
    records = read_effects()
    if checkpoint_id is not None:
        records = [r for r in records if r.get("checkpoint_id") == checkpoint_id]
    if kind is not None:
        records = [r for r in records if _record_matches_type(r, kind)]
    if start is not None:
        records = [r for r in records if r.get("ts", "") >= start]
    if end is not None:
        records = [r for r in records if r.get("ts", "") <= end]
    return list(records)


def reverse(records: list[dict] | None = None) -> list[dict]:
    src = records if records is not None else read_effects()
    return list(reversed(src))


def reversed_effects(checkpoint_id: str | None = None) -> list[dict]:
    recs = effects_by_checkpoint(checkpoint_id) if checkpoint_id else read_effects()
    return list(reversed(recs))


def check_invariants() -> dict:
    """Verify the conservation law over the whole ledger (control records included).

    I1: every record is either attached to a valid checkpoint id, or explicitly
    marked ``uncheckpointed`` with a reason. ``conservation_ok`` is a real
    check, not a restatement of its own inputs: ``uncheckpointed`` counts only
    records that *claim* the exemption, so a record that has neither an anchor
    nor the exemption fails the law instead of quietly balancing the books.
    """
    records = read_ledger()
    total = len(records)
    attached = sum(1 for r in records if r.get("checkpoint_id") is not None)
    uncheckpointed = sum(
        1
        for r in records
        if r.get("checkpoint_id") is None and r.get("uncheckpointed") is True
    )
    violations = []
    for index, r in enumerate(records):
        ckpt = r.get("checkpoint_id")
        if ckpt is None:
            if r.get("uncheckpointed") is not True:
                violations.append(
                    {
                        "index": index,
                        "kind": r.get("kind"),
                        "ts": r.get("ts"),
                        "reason": "null checkpoint not marked uncheckpointed",
                    }
                )
            elif not r.get("uncheckpointed_reason"):
                violations.append(
                    {
                        "index": index,
                        "kind": r.get("kind"),
                        "ts": r.get("ts"),
                        "reason": "uncheckpointed record carries no reason",
                    }
                )
        else:
            if not isinstance(ckpt, str) or not _CHECKPOINT_ID_RE.fullmatch(ckpt):
                violations.append(
                    {
                        "index": index,
                        "kind": r.get("kind"),
                        "ts": r.get("ts"),
                        "reason": "invalid checkpoint_id shape",
                    }
                )
            if r.get("uncheckpointed") is True:
                violations.append(
                    {
                        "index": index,
                        "kind": r.get("kind"),
                        "ts": r.get("ts"),
                        "reason": "attached effect marked uncheckpointed",
                    }
                )
    conservation_ok = total == attached + uncheckpointed
    return {
        "total": total,
        "effects": sum(1 for r in records if r.get("kind") not in CONTROL_KINDS),
        "attached": attached,
        "uncheckpointed": uncheckpointed,
        "conservation_ok": conservation_ok,
        "violations": violations,
        "ok": conservation_ok and not violations,
    }


def append_control(kind: str, checkpoint_id: str, **fields) -> dict:
    """Append a structural ledger record (``checkpoint`` / ``rewind``)."""
    if kind not in CONTROL_KINDS:
        raise ValueError(f"not a control kind: {kind!r}")
    record = {"kind": kind, "reversible": True, "ts": now_iso(), "tool": f"atm_{kind}"}
    record.update(fields)
    record["checkpoint_id"] = checkpoint_id
    return append_effect(record)


def effects_after(
    checkpoint_id: str,
    *,
    created_at: str | None = None,
    workspace: str | None = None,
) -> list[dict]:
    """Effects recorded after ``checkpoint_id``, in the order they happened.

    The boundary is the checkpoint's anchor record's *position* in the ledger,
    so effects that share a timestamp with the checkpoint still land on the
    correct side. Older ledgers written before anchors existed (or a checkpoint
    whose anchor was pruned) fall back to ``created_at``, then to the earliest
    effect attributed to the checkpoint.

    ``workspace`` scopes the window to one workspace. Records stamped before
    workspace tracking existed carry no field and are always included: showing
    an effect of unknown origin is better than hiding a `git push`.
    """
    if not isinstance(checkpoint_id, str) or not _CHECKPOINT_ID_RE.fullmatch(checkpoint_id):
        raise ValueError(f"invalid checkpoint_id: {checkpoint_id!r}")

    ledger = read_ledger()
    boundary = None
    for index, record in enumerate(ledger):
        if record.get("kind") == "checkpoint" and record.get("checkpoint_id") == checkpoint_id:
            boundary = index
            break

    if boundary is not None:
        window = ledger[boundary + 1 :]
    else:
        anchors = [
            r.get("ts", "")
            for r in ledger
            if r.get("checkpoint_id") == checkpoint_id and r.get("ts")
        ]
        cutoff = created_at or (min(anchors) if anchors else "")
        window = [r for r in ledger if r.get("ts", "") >= cutoff]

    effects = [r for r in window if r.get("kind") not in CONTROL_KINDS]
    if workspace is not None:
        effects = [
            r for r in effects if r.get("workspace") in (None, "") or r.get("workspace") == workspace
        ]
    return effects


def reversal_plan(
    checkpoint_id: str,
    *,
    created_at: str | None = None,
    workspace: str | None = None,
) -> dict:
    """What a rewind to ``checkpoint_id`` actually undoes, newest first.

    Ordering is reverse-chronological: a rewind must undo the last thing that
    happened first. ``irreversible`` is returned in that same order so a caller
    can tell the user what the restore cannot reach, most recent first.
    """
    effects = effects_after(checkpoint_id, created_at=created_at, workspace=workspace)
    ordered = list(reversed(effects))
    reversible = [r for r in ordered if r.get("reversible", True)]
    irreversible = [r for r in ordered if not r.get("reversible", True)]
    return {
        "checkpoint_id": checkpoint_id,
        "anchored": any(
            r.get("kind") == "checkpoint" and r.get("checkpoint_id") == checkpoint_id
            for r in read_ledger()
        ),
        "order": [r.get("kind") for r in ordered],
        "reversible": reversible,
        "irreversible": irreversible,
        "total": len(ordered),
    }



def append_effect(record: dict) -> dict:
    normalized = _normalize_effect_record(record)
    append_jsonl(effects_path(), normalized)
    return normalized


def query(
    *,
    checkpoint_id: str | None = None,
    kind: str | None = None,
    effect_type: str | None = None,
    start: str | None = None,
    end: str | None = None,
    since: str | None = None,
    until: str | None = None,
    uncheckpointed: bool | None = None,
) -> list[dict]:
    k = kind or effect_type
    s = start or since
    e = end or until
    recs = replay(checkpoint_id=checkpoint_id, kind=k, start=s, end=e)
    if uncheckpointed is not None:
        recs = [r for r in recs if bool(r.get("uncheckpointed")) == uncheckpointed]
    return recs


__all__ = [
    "CONTROL_KINDS",
    "append_control",
    "append_effect",
    "append_jsonl",
    "check_invariants",
    "effects_after",
    "effects_by_checkpoint",
    "effects_by_time_range",
    "effects_by_type",
    "effects_path",
    "effects_uncheckpointed",
    "query",
    "read_effects",
    "read_jsonl",
    "read_ledger",
    "replay",
    "reversal_plan",
    "reverse",
    "reversed_effects",
]