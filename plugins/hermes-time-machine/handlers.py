"""Tool handlers for hermes-time-machine."""

from __future__ import annotations

import json
import re
import shutil
import threading
from pathlib import Path

from . import snapshot, storage

_CHECKPOINT_ID_RE = re.compile(r"^ckpt_[0-9]{8}T[0-9]{6}_[0-9a-f]{8}$")

_CONFIG: dict = {}
_WORKSPACE: Path | None = None
_WORKSPACE_ERROR: str | None = None
_LAST: str | None = None
# The plugin module is process-global, but a Hermes gateway can hold several
# sessions in different workspaces at once. Attributing an effect to "the last
# checkpoint anyone made" would stamp a sandbox edit onto another project's
# checkpoint, so the last checkpoint is tracked per resolved workspace.
_LAST_BY_WORKSPACE: dict[str, str] = {}
_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# Configuration and workspace
# ---------------------------------------------------------------------------


def _workspace_key() -> str:
    try:
        return str(workspace())
    except Exception:
        return ""


def configure(config: dict | None) -> None:
    global _CONFIG, _WORKSPACE, _WORKSPACE_ERROR, _LAST
    with _LOCK:
        _CONFIG = dict(config or {})
        _WORKSPACE = None
        _WORKSPACE_ERROR = None
        try:
            _WORKSPACE = snapshot.resolve_workspace(_CONFIG.get("workspace"))
        except Exception as exc:  # keep register() alive; fail on first use
            _WORKSPACE_ERROR = str(exc)
        key = str(_WORKSPACE) if _WORKSPACE is not None else ""
        remembered = _LAST_BY_WORKSPACE.get(key)
        if remembered and _load(remembered):
            _LAST = remembered
        else:
            latest = _latest()
            _LAST = latest["id"] if latest else None
            if _LAST:
                _LAST_BY_WORKSPACE[key] = _LAST


def config() -> dict:
    return _CONFIG


def workspace() -> Path:
    global _WORKSPACE, _WORKSPACE_ERROR
    with _LOCK:
        if _WORKSPACE is not None:
            return _WORKSPACE
        if _WORKSPACE_ERROR:
            raise snapshot.SnapshotError(_WORKSPACE_ERROR)
        _WORKSPACE = snapshot.resolve_workspace(_CONFIG.get("workspace"))
        return _WORKSPACE


def last_checkpoint() -> str | None:
    return _LAST


# ---------------------------------------------------------------------------
# Manifest helpers
# ---------------------------------------------------------------------------


def _manifest_path(checkpoint_id: str) -> Path:
    return snapshot.checkpoint_dir(checkpoint_id) / "manifest.json"


def _load(checkpoint_id: str | None) -> dict | None:
    if not checkpoint_id or not _CHECKPOINT_ID_RE.fullmatch(str(checkpoint_id)):
        return None
    path = _manifest_path(str(checkpoint_id))
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _all_manifests() -> list[dict]:
    manifests: list[dict] = []
    for child in storage.checkpoints_dir().iterdir():
        if not child.is_dir():
            continue
        manifest = _load(child.name)
        if manifest:
            manifests.append(manifest)
    manifests.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return manifests


def _latest() -> dict | None:
    """Newest checkpoint for the *current* workspace.

    A global "newest" would hand a fresh workspace somebody else's restore
    point: `atm_rewind` with no argument, or an effect stamped with
    `last_checkpoint()`, would then point at another project's checkpoint.
    Returning ``None`` for a workspace with no checkpoints is the honest
    answer — there is nothing to restore here yet.
    """
    manifests = _all_manifests()
    if _WORKSPACE is None:
        # Not configured yet (tool registered but workspace unresolved): the
        # only defensible answer is the newest record overall.
        return manifests[0] if manifests else None
    key = str(_WORKSPACE)
    for item in manifests:
        if item.get("workspace") == key:
            return item
    return None


def _public(manifest: dict) -> dict:
    return {
        "id": manifest.get("id"),
        "label": manifest.get("label"),
        "created_at": manifest.get("created_at"),
        "auto": manifest.get("auto", False),
        "trigger": manifest.get("trigger"),
        "bytes": manifest.get("bytes"),
        "files": manifest.get("files"),
        "workspace": manifest.get("workspace"),
    }


def _write_manifest(manifest: dict) -> None:
    path = _manifest_path(manifest["id"])
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def _prune() -> None:
    retention = int(_CONFIG.get("retention", 20) or 20)
    if retention >= 1:
        automatic = [item for item in _all_manifests() if item.get("auto")]
        for stale in automatic[retention:]:
            try:
                shutil.rmtree(snapshot.checkpoint_dir(stale["id"]))
            except OSError:
                continue
    _prune_trash()


def _prune_trash(keep: int = 10) -> None:
    """Keep only the most recent rewind backups.

    A rewind moves the previous workspace into ``trash/``; without a cap that
    directory grows forever.
    """
    try:
        dirs = [child for child in storage.trash_dir().iterdir() if child.is_dir()]
        dirs.sort(key=lambda child: child.stat().st_mtime, reverse=True)
        for stale in dirs[keep:]:
            shutil.rmtree(stale, ignore_errors=True)
    except OSError:
        return


# ---------------------------------------------------------------------------
# Core operations
# ---------------------------------------------------------------------------


def create_checkpoint(label: str, trigger: dict | None = None, auto: bool = False) -> dict | None:
    global _LAST
    with _LOCK:
        target = workspace()
        excludes = snapshot.excludes_for(_CONFIG)
        limit = int(_CONFIG.get("max_snapshot_mb", 200) or 200) * 1024 * 1024
        size, _ = snapshot.measure(target, excludes, limit if auto else None)
        if auto and size > limit:
            storage.append_jsonl(
                storage.journal_path(),
                {
                    "type": "checkpoint_skipped",
                    "ts": storage.now_iso(),
                    "reason": "max_snapshot_mb",
                    "bytes": size,
                    "limit": limit,
                },
            )
            return None

        checkpoint_id = storage.new_id()
        try:
            info = snapshot.create(target, checkpoint_id, excludes)
        except Exception:
            shutil.rmtree(snapshot.checkpoint_dir(checkpoint_id), ignore_errors=True)
            raise

        manifest = {
            "id": checkpoint_id,
            "label": label,
            "created_at": storage.now_iso(),
            "auto": auto,
            "trigger": trigger or {},
            "workspace": str(target),
            "excludes": sorted(excludes),
            "archive": info["archive"],
            "bytes": info["bytes"],
            "files": info["files"],
        }
        _write_manifest(manifest)
        storage.append_jsonl(
            storage.journal_path(),
            {"type": "checkpoint", "ts": manifest["created_at"], **manifest},
        )
        # Anchor the ledger at the checkpoint's own position in the append-only
        # stream. Without this, "effects since checkpoint C" is a timestamp
        # guess that mis-files anything written in the same clock tick.
        storage.append_control(
            "checkpoint",
            checkpoint_id,
            ts=manifest["created_at"],
            label=manifest["label"],
            auto=auto,
            trigger=manifest["trigger"],
        )
        _LAST = checkpoint_id
        _LAST_BY_WORKSPACE[str(target)] = checkpoint_id
        _prune()
        return manifest


def _resolve_id(value: str | None) -> dict | None:
    return _load(value) if value else (_load(_LAST) or _latest())


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------


def effects_since_anchor(
    manifest: dict,
    *,
    kind: str | None = None,
    uncheckpointed: bool | None = None,
) -> list[dict]:
    """Effects after a checkpoint, using the ledger anchor rather than the clock.

    ``atm_effects(since=<checkpoint>)`` and ``atm_rewind`` must answer the same
    question with the same records; sharing one window keeps them honest.
    """
    records = storage.effects_after(
        manifest["id"],
        created_at=manifest.get("created_at"),
        workspace=_workspace_key() or None,
    )
    if kind:
        records = [r for r in records if r.get("kind") == kind]
    if uncheckpointed is not None:
        records = [r for r in records if bool(r.get("uncheckpointed")) == uncheckpointed]
    return records


def atm_checkpoint(args: dict, **kwargs) -> str:
    try:
        label = str(args.get("label") or "manual").strip()[:120]
        manifest = create_checkpoint(
            label,
            {"type": "manual", "tool": kwargs.get("tool_name")},
            auto=False,
        )
        return json.dumps({"ok": True, "checkpoint": _public(manifest or {})})
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)})


def atm_list(args: dict, **kwargs) -> str:
    try:
        limit = max(1, min(int(args.get("limit") or 20), 200))
        wanted = args.get("workspace")
        manifests = _all_manifests()
        if wanted:
            manifests = [item for item in manifests if item.get("workspace") == str(wanted)]
        elif _WORKSPACE is not None:
            # Listing another project's checkpoints invites restoring one into
            # this workspace, which would overwrite these files with foreign
            # content. Scope the default view; `workspace` opts out explicitly.
            manifests = [item for item in manifests if item.get("workspace") == str(_WORKSPACE)]
        items = [_public(item) for item in manifests[:limit]]
        return json.dumps(
            {
                "ok": True,
                "count": len(items),
                "workspace": str(_WORKSPACE) if _WORKSPACE is not None else None,
                "checkpoints": items,
            }
        )
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)})


def atm_effects(args: dict, **kwargs) -> str:
    try:
        # Determine time boundary from `since` (checkpoint id or ISO) if provided.
        manifest = None
        since_raw = args.get("since")
        if since_raw and (not args.get("start") and not args.get("end") and not args.get("checkpoint_id")):
            if _CHECKPOINT_ID_RE.fullmatch(str(since_raw)):
                # A checkpoint-shaped `since` that does not exist must fail loudly.
                # Falling through to "no boundary" would silently answer a
                # question about one checkpoint with the entire ledger.
                manifest = _load(str(since_raw))
                if manifest is None:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": f"Unknown checkpoint: {since_raw}",
                            "since": str(since_raw),
                        }
                    )
            else:
                manifest = None

        checkpoint_filter = args.get("checkpoint_id")

        kind = args.get("kind") or args.get("effect_type") or args.get("type")

        start = args.get("start") or args.get("since_ts") or args.get("from")
        end = args.get("end") or args.get("until") or args.get("to")
        if start is None and since_raw and manifest is None:
            # Treat a non-checkpoint `since` value as an ISO timestamp boundary.
            if not _CHECKPOINT_ID_RE.fullmatch(str(since_raw)):
                start = str(since_raw)

        if manifest is not None and start is None and end is None and checkpoint_filter is None:
            # default behavior: effects since checkpoint created_at
            start = manifest.get("created_at")

        uncp = args.get("uncheckpointed")
        if isinstance(uncp, str):
            uncp = uncp.lower() in ("true", "1", "yes")

        if manifest is None:
            records = storage.query(
                checkpoint_id=checkpoint_filter,
                kind=kind,
                start=start,
                end=end,
                uncheckpointed=uncp,
            )
        else:
            records = effects_since_anchor(manifest, kind=kind, uncheckpointed=uncp)

        # Optional limit
        limit = args.get("limit")
        if limit is not None:
            try:
                records = records[: int(limit)]
            except (TypeError, ValueError):
                pass

        blocking = [record for record in records if not record.get("reversible", True)]
        return json.dumps(
            {
                "ok": True,
                "since": manifest.get("id") if manifest else None,
                "checkpoint_id": checkpoint_filter,
                "effects": records,
                "irreversible": blocking,
                "safe_to_rewind": not blocking,
                "count": len(records),
                "invariants": storage.check_invariants(),
            }
        )
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)})


def atm_rewind(args: dict, **kwargs) -> str:
    try:
        manifest = _resolve_id(args.get("checkpoint_id"))
        if not manifest:
            return json.dumps({"ok": False, "error": "No checkpoint found."})

        # A checkpoint carries the absolute path it was taken from. Restoring
        # it somewhere else would delete this workspace's files and replace
        # them with another project's contents — data loss with a green OK.
        current = str(_WORKSPACE) if _WORKSPACE is not None else None
        origin = manifest.get("workspace")
        if current and origin and origin != current and not args.get("allow_workspace_mismatch"):
            return json.dumps(
                {
                    "ok": False,
                    "error": (
                        f"Checkpoint {manifest['id']} was taken in {origin}, not in {current}. "
                        "Refusing to overwrite this workspace with another project's snapshot."
                    ),
                    "checkpoint": _public(manifest),
                    "hint": (
                        "Pass allow_workspace_mismatch=true if the project was moved or "
                        "renamed and you really want this snapshot here."
                    ),
                }
            )

        plan = storage.reversal_plan(
            manifest["id"],
            created_at=manifest.get("created_at"),
            workspace=_workspace_key() or None,
        )
        blocking = plan["irreversible"]

        if not args.get("confirm"):
            return json.dumps(
                {
                    "ok": True,
                    "preview": True,
                    "checkpoint": _public(manifest),
                    "reversal_plan": plan,
                    "irreversible": blocking,
                    "safe_to_rewind": not blocking,
                    "hint": (
                        "Call again with confirm=true to restore the workspace."
                        if not blocking
                        else "Call again with confirm=true and allow_irreversible=true to restore files anyway."
                    ),
                }
            )

        if blocking and not args.get("allow_irreversible"):
            return json.dumps(
                {
                    "ok": False,
                    "error": "Irreversible effects happened after this checkpoint. They cannot be undone.",
                    "checkpoint": _public(manifest),
                    "reversal_plan": plan,
                    "irreversible": blocking,
                    "hint": "Call again with allow_irreversible=true to restore files anyway.",
                }
            )

        result = snapshot.restore(workspace(), manifest["id"], snapshot.excludes_for(_CONFIG))
        storage.append_jsonl(
            storage.journal_path(),
            {
                "type": "rewind",
                "ts": storage.now_iso(),
                "checkpoint_id": manifest["id"],
                "previous_contents": result["previous_contents"],
                "reversed": plan["total"],
                "acknowledged": [item.get("kind") for item in blocking],
            },
        )
        # Record the reversal itself. The ledger is append-only (invariant I2):
        # a rewind is an event, not an edit to history.
        storage.append_control(
            "rewind",
            manifest["id"],
            reversed_count=plan["total"],
            reversed_order=plan["order"],
            irreversible=[item.get("kind") for item in blocking],
            acknowledged=bool(blocking),
        )
        return json.dumps(
            {
                "ok": True,
                "restored": _public(manifest),
                "previous_contents": result["previous_contents"],
                "moved_entries": result["moved_entries"],
                "preserved_entries": result.get("preserved_entries", []),
                "reversal_plan": plan,
            }
        )
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)})


def atm_fork(args: dict, **kwargs) -> str:
    try:
        manifest = _resolve_id(args.get("checkpoint_id"))
        if not manifest:
            return json.dumps({"ok": False, "error": "No checkpoint found."})

        base = workspace()
        suffix = str(args.get("name") or "").strip()
        suffix = "-" + "".join(ch for ch in suffix if ch.isalnum() or ch in "-_") if suffix else ""
        destination = base.parent / f"{base.name}-fork{suffix}"
        if destination.exists():
            destination = base.parent / f"{base.name}-fork{suffix}-{storage.new_id()[-6:]}"

        snapshot.extract_to(manifest["id"], destination)
        storage.append_jsonl(
            storage.journal_path(),
            {
                "type": "fork",
                "ts": storage.now_iso(),
                "checkpoint_id": manifest["id"],
                "destination": str(destination),
            },
        )
        return json.dumps({"ok": True, "checkpoint": _public(manifest), "path": str(destination)})
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)})
