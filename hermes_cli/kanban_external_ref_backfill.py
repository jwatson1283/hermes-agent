"""Copy external tracker refs out of ``tasks.idempotency_key`` into ``external_ref``.

Copy-only backfill for the kanban ``external_ref`` migration. See
``external_ref_spec.md`` §3.6 (classification) and §7 (rollback).

Rules enforced here:

* ``idempotency_key`` is never rewritten. It stays the dedupe key;
  ``external_ref`` is derived evidence. A row whose key is a true idempotency
  key is left alone.
* Only enumerated legacy grammars are treated as refs. Unknown shapes are
  reported as ``not_ref``/``unresolved`` rather than guessed at — no defaulting
  in either direction.
* Rows whose ``external_ref`` is already set are never overwritten. A value
  that differs from the derived ref is a manual override: it is reported as a
  conflict and left untouched.
* Apply is one transaction, preceded by a SQLite backup and followed by an
  idempotent re-plan. Re-running after a successful apply changes nothing
  (``updated=0``, every ref row ``already_correct``).
* Rollback clears only the rows recorded in the manifest, and only while
  ``external_ref`` still equals the value the backfill wrote. A human edit in
  between is skipped, not clobbered.

CLI::

    python -m hermes_cli.kanban_external_ref_backfill --db <kanban.db>              # dry-run plan
    python -m hermes_cli.kanban_external_ref_backfill --db <kanban.db> --apply       # backup + commit + manifest
    python -m hermes_cli.kanban_external_ref_backfill --db <kanban.db> --verify      # read-only acceptance check
    python -m hermes_cli.kanban_external_ref_backfill --db <kanban.db> \
        --rollback F.json --apply                                                    # scoped rollback
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from hermes_cli.kanban_db import normalize_external_ref

HERMES_AGENT_OWNER = "NousResearch"
HERMES_AGENT_REPO = "hermes-agent"

# GitHub issue/PR URLs. Discussion URLs are deliberately not tracked: the
# supported gh locator kinds are issue/pr/advisory.
_GH_ITEM_URL_RE = re.compile(
    r"https?://(?:www\.)?github\.com/(?P<owner>[^/\s]+)/(?P<repo>[^/\s]+)/"
    r"(?P<kind>issues|pull)/(?P<id>\d+)(?=[/?#\s]|$)",
    re.IGNORECASE,
)

# Hacker News item URLs. Only /item?id=N is a tracker object; /front?day= and
# /newest are listings, and a bare hn:<slug> is a watcher token, not an item.
_HN_ITEM_URL_RE = re.compile(
    r"https?://(?:www\.)?news\.ycombinator\.com/item\?(?:[^\s#]*&)?id=(?P<id>\d+)(?=&|#|$)",
    re.IGNORECASE,
)

# Direct grammars: legacy key prefix -> gh kind on NousResearch/hermes-agent.
_DIRECT_GH_GRAMMARS: tuple[tuple[str, str], ...] = (
    (r"gh-hermes-agent-pr-(\d+)", "pr"),
    (r"gh-hermes-agent-issue-(\d+)", "issue"),
    (r"gh-pr-(\d+)", "pr"),
    (r"gh-issue-(\d+)", "issue"),
    (r"hermes-pr-(\d+)", "pr"),
    (r"hermes-issue-(\d+)", "issue"),
    (r"hermes-agent-(\d+)", "issue"),
    (r"issue-(\d+)", "issue"),
    (r"pr-(\d+)", "pr"),
)

# Colon variants of the hermes-* direct grammars (legacy keys used both).
_COLON_GH_GRAMMARS: tuple[tuple[str, str], ...] = (
    (r"hermes-pr:(\d+)", "pr"),
    (r"hermes-issue:(\d+)", "issue"),
)


# watch-ghn-<hash>[-YYYYMMDD]: notification dedupe token, not an id.
_WATCH_GHN_RE = re.compile(r"^watch-ghn-[0-9a-f]+(?:-\d{8})?$", re.IGNORECASE)


class BackfillError(RuntimeError):
    """The migration cannot run safely; nothing was changed."""


@dataclass(frozen=True)
class Classification:
    """Outcome of classifying one ``idempotency_key``.

    ``ref`` is the canonical ``external_ref`` when the key encodes a tracker
    object. ``reason`` is populated when it does not; ``basis`` records where
    the ref came from (``key`` grammar, ``body-source``, ``body-title``, or
    ``body-single-url`` for notification hashes whose body names one object).
    """

    ref: Optional[str] = None
    basis: str = ""
    reason: str = ""


def _gh_ref(owner: str, repo: str, kind: str, number: str) -> str:
    return f"gh:{owner}/{repo}#{kind}-{number}"


def _hermes_ref(number: str, kind: str) -> str:
    return _gh_ref(HERMES_AGENT_OWNER, HERMES_AGENT_REPO, kind, number)


def _gh_item_urls(text: Optional[str]) -> list[tuple[str, str, str, str]]:
    """Every distinct ``owner/repo#kind-<id>`` named by ``text``."""
    seen: dict[tuple[str, str, str, str], None] = {}
    for m in _GH_ITEM_URL_RE.finditer(text or ""):
        kind = "pr" if m.group("kind").lower() == "pull" else "issue"
        seen.setdefault((m.group("owner"), m.group("repo"), kind, m.group("id")), None)
    return list(seen)


def _hn_item_ids(text: Optional[str]) -> list[int]:
    return [int(m.group("id")) for m in _HN_ITEM_URL_RE.finditer(text or "")]


def _hermes_ref_for_number(
    text: Optional[str], number: int, kind: Optional[str] = None
) -> tuple[Optional[str], bool]:
    """Find a single NousResearch/hermes-agent ``#kind-<number>`` in ``text``.

    Returns ``(ref, ambiguous)``. ``ambiguous`` is True when the body names the
    number but not as one clean hermes-agent ref (wrong repo/kind, or several
    hits), so the caller must not fall back to a guess.
    """
    hits = [
        (owner, repo, k, i)
        for (owner, repo, k, i) in _gh_item_urls(text)
        if i.isdigit()
        and int(i) == number
        and owner.lower() == HERMES_AGENT_OWNER.lower()
        and repo.lower() == HERMES_AGENT_REPO.lower()
        and (kind is None or k == kind)
    ]
    if len(hits) == 1:
        owner, repo, k, i = hits[0]
        return _gh_ref(owner, repo, k, i), False
    if any(i.isdigit() and int(i) == number for (_, _, _, i) in _gh_item_urls(text or "")):
        return None, True
    return None, False


def _body_hn_item(text: Optional[str], number: int) -> bool:
    ids = _hn_item_ids(text)
    return ids.count(number) == 1


def _title_issue_pr_number(title: Optional[str], number: int) -> Optional[str]:
    """Parse a leading ``Issue #<n>`` / ``PR #<n>`` title (the watch-gh fallback)."""
    m = re.match(r"^\s*((?:issue|pr)\s*#)(\d+)\b", title or "", re.IGNORECASE)
    if m and int(m.group(2)) == number:
        return "pr" if m.group(1).lower().startswith("pr") else "issue"
    return None


def classify_external_ref_key(
    key: Optional[str], *, body: Optional[str] = None, title: Optional[str] = None
) -> Classification:
    """Classify one ``idempotency_key`` as a tracker ref or not.

    This is the single source of truth for the backfill and for ``--verify``;
    both must agree, so verification cannot drift from the migration.
    """
    k = (key or "").strip()
    if not k:
        return Classification(reason="empty-key")

    low = k.lower()

    # 1. Already-canonical refs (gh:, linear:, jira:, url:). Copying these is
    #    idempotent and keeps the column honest on boards that wrote refs early.
    if re.match(r"^(gh|linear|jira|url):", low):
        try:
            ref = normalize_external_ref(k)
        except ValueError:
            return Classification(reason="malformed-ref")
        if ref:
            return Classification(ref, basis="already-ref")
        return Classification(reason="malformed-ref")

    # 2. Bare URLs and hermes-issues:<url> / hermes-issues:<kind>:<id>.
    url: Optional[str] = None
    if low.startswith(("http://", "https://")):
        url = k
    elif low.startswith("hermes-issues:"):
        rest = k.split(":", 1)[1]
        if rest.lower().startswith(("http://", "https://")):
            url = rest
        else:
            m = re.fullmatch(r"(pr|issue|advisory):(\d+)", rest, re.IGNORECASE)
            if m:
                return Classification(_hermes_ref(m.group(2), m.group(1).lower()), basis="key")
            return Classification(reason="hermes-issues-not-a-ref")

    if url:
        gh = _gh_item_urls(url)
        if len(gh) == 1:
            return Classification(_gh_ref(*gh[0]), basis="key")
        try:
            # Non-GitHub URLs are recorded verbatim as url:<href> per the spec.
            return Classification(normalize_external_ref("url:" + url), basis="key")
        except ValueError:
            return Classification(reason="url-invalid")

    # 3. Direct id grammars (repo/kind fixed by the key itself).
    for pattern, kind in _DIRECT_GH_GRAMMARS:
        m = re.fullmatch(pattern, k)
        if m:
            return Classification(_hermes_ref(m.group(1), kind), basis="key")

    # 3b. Bare-number grammars: the key carries only the id. Resolve repo and
    #     kind only from a single unambiguous NousResearch/hermes-agent URL in
    #     the body; if the body does not pin it, leave NULL (never guess).
    bare = re.fullmatch(r"gh-(\d+)|gh-hermes-(\d+)|hermes-issues-(\d+)|(\d+)", k)
    if bare:
        number = next(g for g in bare.groups() if g is not None)
        ref, ambiguous = _hermes_ref_for_number(body, int(number))
        if ref:
            return Classification(ref, basis="body-source")
        if ambiguous:
            return Classification(reason="body-ambiguous")
        return Classification(reason="number-without-body-pinning")

    # 3c. Colon variants of the direct grammars.
    for pattern, kind in _COLON_GH_GRAMMARS:
        m = re.fullmatch(pattern, k)
        if m:
            return Classification(_hermes_ref(m.group(1), kind), basis="key")

    # 4. Notification watchers. The key is an id or a dedupe token; the body
    #    (or, for watch-gh, the title) carries the object.
    m = re.fullmatch(r"watch-gh-hermes-agent-pr-(\d+)", k)
    if m:
        return Classification(_hermes_ref(m.group(1), "pr"), basis="key")

    m = re.fullmatch(r"watch-gh-(\d+)", k)
    if m:
        number = int(m.group(1))
        ref, ambiguous = _hermes_ref_for_number(body, number)
        if ref:
            return Classification(ref, basis="body-source")
        if ambiguous:
            return Classification(reason="body-ambiguous")
        kind = _title_issue_pr_number(title, number)
        if kind:
            return Classification(_hermes_ref(str(number), kind), basis="body-title")
        return Classification(reason="watch-gh-no-body-or-title")

    if k.startswith("watch-hn-"):
        ids = {int(m.group(1)) for m in _HN_ITEM_URL_RE.finditer(body or "")}
        if len(ids) == 1:
            return Classification(f"hn:item-{ids.pop()}", basis="body-source")
        if ids:
            return Classification(reason="watch-hn-ambiguous")
        m = re.fullmatch(r"watch-hn-(\d+)", k)
        if m:
            number = int(m.group(1))
            # Numeric watch-hn ids are HN item ids while they stay plausible
            # (<=10 digits). Longer values are RSS/hash ids, not Hacker News
            # items — leave NULL rather than mint a bogus ref.
            if number <= 9_999_999_999:
                return Classification(f"hn:item-{number}", basis="key")
            return Classification(reason="watch-hn-not-an-item-id")
        return Classification(reason="watch-hn-no-body-url")

    if re.fullmatch(r"watch-email-\d+", k):
        return Classification(reason="email-watcher-token")

    if k.startswith("watch-rel-"):
        # Release watcher: a tag, not an issue/PR/advisory object. The spec's
        # gh locator has no release kind, so this stays out of external_ref.
        return Classification(reason="release-watcher-token")

    for pattern, kind in (
        (r"watcher-hermes-issues-(\d+)", None),
        (r"watcher-hermes-(\d+)", None),
        (r"watcher-gh-(\d+)", None),
        (r"watcher-pr-(\d+)", "pr"),
        (r"watcher-issue-(\d+)", "issue"),
        (r"hn-hermes-(\d+)", None),
    ):
        m = re.fullmatch(pattern, k)
        if m:
            number = int(m.group(1))
            ref, ambiguous = _hermes_ref_for_number(body, number, kind)
            if ref:
                return Classification(ref, basis="body-source")
            if ambiguous:
                return Classification(reason="body-ambiguous")
            return Classification(reason="watcher-no-body-url")

    if _WATCH_GHN_RE.match(k):
        hits = set(_gh_item_urls(body))
        if len(hits) == 1:
            return Classification(_gh_ref(*hits.pop()), basis="body-single-url")
        if not hits:
            return Classification(reason="watch-ghn-no-tracker-url")
        return Classification(reason="watch-ghn-ambiguous")

    if low.startswith("watcher:"):
        rest = k.split(":", 1)[1]
        m = re.fullmatch(r"gh:(pr|issue|advisory):(\d+)", rest, re.IGNORECASE)
        if m:
            return Classification(_hermes_ref(m.group(2), m.group(1).lower()), basis="key")
        if rest.lower().startswith("hn:"):
            return Classification(reason="hn-watcher-token")
        if rest.lower().startswith(("http://", "https://")):
            hits = _gh_item_urls(rest)
            if len(hits) == 1:
                return Classification(_gh_ref(*hits[0]), basis="key")
            return Classification(reason="watcher-non-tracker-url")
        return Classification(reason="watcher-unknown")

    # 5. Every other watch-/watcher-/hn- token is a dedupe/watcher key, not a
    #    tracker ref: slugs, hashes, dates, email inboxes, release tags.
    if k.startswith(("watch-", "watcher-", "hn-")):
        return Classification(reason="watcher-token")

    # 6. Anything else is a true idempotency key (free-form, no ref grammar).
    return Classification(reason="true-idempotency-key")


def _utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _db_file(conn: sqlite3.Connection) -> Optional[str]:
    for row in conn.execute("PRAGMA database_list"):
        if row and row[2]:
            return str(row[2])
    return None


def _sqlite_backup(src_path: str, dst_path: str) -> None:
    src = sqlite3.connect(src_path)
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _fetch_key_rows(conn: sqlite3.Connection) -> list[tuple]:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
    missing = {"idempotency_key", "external_ref"} - cols
    if missing:
        raise BackfillError(
            "tasks table is missing " + ", ".join(sorted(missing))
            + "; run the kanban external_ref migration before backfilling"
        )
    return list(
        conn.execute(
            "SELECT id, title, body, idempotency_key, external_ref FROM tasks "
            "WHERE idempotency_key IS NOT NULL AND TRIM(idempotency_key) <> '' "
            "ORDER BY id"
        )
    )


def _plan(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = _fetch_key_rows(conn)
    planned: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    not_ref_reasons: dict[str, int] = {}
    ref_rows = 0
    already_correct = 0
    kept = 0

    for row in rows:
        # row tuple: id, title, body, idempotency_key, external_ref
        key = row[3]
        cls = classify_external_ref_key(key, body=row[2], title=row[1])
        current = row[4]
        if cls.ref is None:
            not_ref_reasons[cls.reason] = not_ref_reasons.get(cls.reason, 0) + 1
            if current:
                kept += 1
            continue
        ref_rows += 1
        if current is None or current == "":
            planned.append(
                {
                    "id": row[0],
                    "idempotency_key": key,
                    "external_ref": cls.ref,
                    "basis": cls.basis,
                }
            )
        elif current == cls.ref:
            already_correct += 1
        else:
            conflicts.append(
                {
                    "id": row[0],
                    "idempotency_key": key,
                    "derived_external_ref": cls.ref,
                    "existing_external_ref": current,
                    "basis": cls.basis,
                }
            )

    return {
        "rows_with_key": len(rows),
        "ref_rows": ref_rows,
        "not_ref_rows": len(rows) - ref_rows,
        "to_update": len(planned),
        "already_correct": already_correct,
        "conflict": len(conflicts),
        "kept": kept,
        "not_ref_reasons": dict(sorted(not_ref_reasons.items())),
        "planned": planned,
        "conflicts": conflicts,
    }


def backfill_external_ref(
    conn: sqlite3.Connection,
    *,
    board: str = "?",
    apply: bool = False,
    manifest_path: Optional[str | Path] = None,
    backup_path: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Copy refs from ``idempotency_key`` into ``external_ref``.

    ``apply=False`` (default) is a dry-run: nothing is written. With ``apply``
    a SQLite backup is taken first, all updates commit in one transaction, and
    a manifest is written afterwards. The result includes a post-apply re-plan
    so the caller can assert ``to_update == 0``.
    """
    db_path = _db_file(conn)
    plan = _plan(conn)

    result: dict[str, Any] = {
        "board": board,
        "db_path": db_path,
        "mode": "apply" if apply else "dry-run",
        "rows_with_key": plan["rows_with_key"],
        "ref_rows": plan["ref_rows"],
        "not_ref_rows": plan["not_ref_rows"],
        "to_update": plan["to_update"],
        "already_correct": plan["already_correct"],
        "conflict": plan["conflict"],
        "kept": plan["kept"],
        "not_ref_reasons": plan["not_ref_reasons"],
        "conflicts": plan["conflicts"],
        "backup_path": None,
        "manifest_path": None,
        "applied": 0,
        "post_apply": None,
    }

    if not apply:
        if manifest_path:
            _write_json_atomic(
                Path(manifest_path),
                {
                    "tool": "hermes kanban backfill-external-ref",
                    "board": board,
                    "db_path": db_path,
                    "mode": "dry-run",
                    "dry_run": True,
                    "created_at": _utcnow(),
                    "counts": {
                        k: plan[k]
                        for k in (
                            "rows_with_key",
                            "ref_rows",
                            "not_ref_rows",
                            "to_update",
                            "already_correct",
                            "conflict",
                            "kept",
                        )
                    },
                    "not_ref_reasons": plan["not_ref_reasons"],
                    "rows": plan["planned"],
                    "conflicts": plan["conflicts"],
                },
            )
            result["manifest_path"] = str(manifest_path)
        return result

    if apply and backup_path is None and db_path and plan["to_update"] > 0:
        backup_path = f"{db_path}.backup-external-ref-{_stamp()}"

    if backup_path:
        if not db_path:
            raise BackfillError("--backup requires a file-backed board database")
        backup = Path(backup_path)
        _sqlite_backup(db_path, str(backup))
        result["backup_path"] = str(backup)

    applied_rows: list[dict[str, Any]] = []
    if plan["to_update"]:
        if not db_path:
            raise BackfillError("apply requires a file-backed board database")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for row in plan["planned"]:
                cur = conn.execute(
                    "UPDATE tasks SET external_ref = ? "
                    "WHERE id = ? AND (external_ref IS NULL OR TRIM(external_ref) = '')",
                    (row["external_ref"], row["id"]),
                )
                if cur.rowcount != 1:
                    raise BackfillError(
                        f"task {row['id']} changed during the backfill; rolling back"
                    )
                applied_rows.append(row)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    # Post-apply re-plan: the invariant is that no ref row still needs a copy.
    post = _plan(conn)
    result["applied"] = len(applied_rows)
    result["post_apply"] = {
        "to_update": post["to_update"],
        "already_correct": post["already_correct"],
        "conflict": post["conflict"],
        "kept": post["kept"],
        "not_ref_reasons": post["not_ref_reasons"],
    }

    if manifest_path is None:
        manifest_path = (
            f"{db_path}.external-ref-backfill-{_stamp()}.json"
            if db_path
            else None
        )
    if manifest_path:
        _write_json_atomic(
            Path(manifest_path),
            {
                "tool": "hermes kanban backfill-external-ref",
                "board": board,
                "db_path": db_path,
                "mode": "apply",
                "applied_at": _utcnow(),
                "counts": {
                    "rows_with_key": result["rows_with_key"],
                    "ref_rows": result["ref_rows"],
                    "not_ref_rows": result["not_ref_rows"],
                    "updated": result["applied"],
                    "already_correct": result["already_correct"],
                    "conflict": result["conflict"],
                    "kept": result["kept"],
                },
                "not_ref_reasons": result["not_ref_reasons"],
                "rows": applied_rows,
                "conflicts": result["conflicts"],
                "backup_path": result["backup_path"],
            },
        )
        result["manifest_path"] = str(manifest_path)

    return result


def verify_external_ref(conn: sqlite3.Connection, *, board: str = "?") -> dict[str, Any]:
    """Read-only acceptance check.

    ``missing``: ref rows whose ``external_ref`` is empty (the acceptance
    failure). ``conflicts``: ref rows whose ``external_ref`` was set to a
    different value by a human — reported, not auto-corrected.
    """
    plan = _plan(conn)
    return {
        "board": board,
        "ok": plan["to_update"] == 0,
        "rows_with_key": plan["rows_with_key"],
        "ref_rows": plan["ref_rows"],
        "not_ref_rows": plan["not_ref_rows"],
        "missing": plan["to_update"],
        "already_correct": plan["already_correct"],
        "conflicts": plan["conflict"],
        "kept": plan["kept"],
        "not_ref_reasons": plan["not_ref_reasons"],
        "conflict_rows": plan["conflicts"],
    }


def rollback_external_ref(
    conn: sqlite3.Connection,
    manifest_path: str | Path,
    *,
    apply: bool = False,
    board: str = "?",
) -> dict[str, Any]:
    """Clear ``external_ref`` for manifest rows, only where it still matches.

    Defaults to a dry-run; pass ``apply=True`` to write. Rows a human changed
    are skipped and reported, never clobbered.
    """
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    rows = manifest.get("rows") or []
    targets = [
        {"id": r["id"], "external_ref": r["external_ref"]}
        for r in rows
        if r.get("id") and r.get("external_ref")
    ]

    result: dict[str, Any] = {
        "board": board,
        "mode": "apply" if apply else "dry-run",
        "manifest": str(manifest_path),
        "targets": len(targets),
        "cleared": 0,
        "skipped": [],
    }
    if not apply:
        return result

    conn.execute("BEGIN IMMEDIATE")
    try:
        for row in targets:
            cur = conn.execute(
                "UPDATE tasks SET external_ref = NULL "
                "WHERE id = ? AND external_ref IS ?",
                (row["id"], row["external_ref"]),
            )
            if cur.rowcount == 1:
                result["cleared"] += 1
            else:
                result["skipped"].append(row["id"])
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return result


def _default_manifest(db_path: str | Path) -> Path:
    return Path(str(db_path) + ".external-ref-manifest.json")


def _print_plan(result: dict[str, Any]) -> None:
    print(
        f"rows_with_key={result.get('rows_with_key')} ref_rows={result.get('ref_rows')} "
        f"not_ref={result.get('not_ref_rows')}"
    )
    print(
        f"to_update={result.get('to_update')} already_correct={result.get('already_correct')} "
        f"conflict={result.get('conflict')} kept={result.get('kept')}"
    )
    for row in result.get("conflicts") or []:
        print(f"  conflict: {row}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Copy external tracker refs from tasks.idempotency_key into tasks.external_ref."
    )
    parser.add_argument("--db", required=True, help="Path to the kanban SQLite database.")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Back up, commit, and write a manifest (default: dry-run).",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Read-only acceptance check (no writes).",
    )
    parser.add_argument("--rollback", metavar="MANIFEST", help="Roll back using a manifest (requires --apply).")
    parser.add_argument("--manifest", help="Manifest path (default: <db>.external-ref-manifest.json).")
    parser.add_argument("--quiet", action="store_true", help="Print only a short summary.")
    args = parser.parse_args(argv)

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    try:
        if args.rollback:
            if not args.apply:
                print("error: --rollback requires --apply", file=sys.stderr)
                return 2
            manifest = args.manifest or args.rollback
            result = rollback_external_ref(conn, manifest, apply=True)
            if not args.quiet:
                print(
                    f"rollback: targets={result['targets']} cleared={result['cleared']} "
                    f"skipped={len(result['skipped'])}"
                )
                if result["skipped"]:
                    print(f"  skipped (manual edits): {', '.join(result['skipped'])}")
            return 0

        if args.verify:
            result = verify_external_ref(conn, board=os.path.basename(args.db))
            if not args.quiet:
                print(
                    f"verify: ok={result['ok']} missing={result['missing']} "
                    f"conflict={result['conflicts']} already_correct={result['already_correct']} "
                    f"not_ref={result['not_ref_rows']}"
                )
            return 0 if result["ok"] else 1

        if args.apply:
            manifest = args.manifest or _default_manifest(args.db)
            result = backfill_external_ref(conn, apply=True, manifest_path=manifest)
            if not args.quiet:
                print(f"applied={result['applied']} backup={result.get('backup_path')}")
                print(f"manifest={result.get('manifest_path')}")
                print(f"post_apply={result.get('post_apply')}")
            return 0

        _print_plan(_plan(conn))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())