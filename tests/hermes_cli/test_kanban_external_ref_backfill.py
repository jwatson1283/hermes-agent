"""Backfill grammars and migration semantics.

The classifier is where regressions hide: a regex that silently stops matching
turns a ref into a true idempotency key, and a number-only grammar that guesses
a repo invents a ref. These tests pin both directions — refs must resolve, and
ambiguous numbers must stay NULL.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_external_ref_backfill import (
    backfill_external_ref,
    classify_external_ref_key,
    rollback_external_ref,
    verify_external_ref,
)


@pytest.fixture()
def conn(tmp_path):
    db = tmp_path / "backfill.db"
    kbc.init_db(db)
    with kbc.connect(db) as c:
        yield c


def _insert(conn, task_id, key, *, body="", title="", external_ref=None):
    conn.execute(
        "INSERT INTO tasks "
        "(id, title, body, idempotency_key, external_ref, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'todo', '2026-01-01T00:00:00Z')",
        (task_id, title, body, key, external_ref),
    )
    conn.commit()


def _classify(key, body="", title=""):
    return classify_external_ref_key(key, body=body, title=title)


# ---------------------------------------------------------------------------
# GitHub URL extraction
# ---------------------------------------------------------------------------


def test_gh_url_item_and_pr():
    for kind in ("issues", "pull"):
        cls = _classify(f"hermes-issues:https://github.com/NousResearch/hermes-agent/{kind}/151724")
        assert cls.ref == f"gh:NousResearch/hermes-agent#{'issue' if kind == 'issues' else 'pr'}-151724"
        assert cls.basis == "key"


def test_gh_url_www_and_query_is_ignored_for_ref():
    # The regex stops at the id; query strings must not leak into the locator.
    cls = _classify(
        "watch-ghn-abc:https://www.github.com/NousResearch/hermes-agent/pull/164972?tab=reads"
    )
    # The key grammar is not a bare URL, so this stays unresolved rather than
    # being parsed as one — the grammar, not the URL, decides.
    assert cls.ref is None


def test_bare_github_repo_url_is_a_url_ref():
    # A repo homepage is not an issue/pr URL; the normalizer keeps it as url:.
    cls = _classify("https://github.com/thisisme6598/gemini_files/")
    assert cls.ref == "url:https://github.com/thisisme6598/gemini_files/"
    assert cls.basis == "key"


# ---------------------------------------------------------------------------
# Number-only grammars: resolve from the body, never guess.
# ---------------------------------------------------------------------------

HERMES_BODY = (
    "Fix something\n\n"
    "https://github.com/NousResearch/hermes-agent/issues/151724\n"
)


def test_bare_gh_number_resolves_from_body():
    cls = _classify("gh-151724", body=HERMES_BODY)
    assert cls.ref == "gh:NousResearch/hermes-agent#issue-151724"
    assert cls.basis == "body-source"


def test_bare_number_without_body_is_null():
    cls = _classify("149780")
    assert cls.ref is None
    assert cls.reason == "number-without-body-pinning"


def test_bare_number_from_non_hermes_body_is_null():
    body = "https://github.com/jwatson1283/FeltBoardFX/issues/151724\n"
    cls = _classify("151724", body=body)
    assert cls.ref is None
    assert cls.reason == "body-ambiguous"


def test_bare_number_prefers_hermes_agent_when_both_repos_mention_it():
    body = (
        "https://github.com/NousResearch/hermes-agent/issues/151724\n"
        "https://github.com/jwatson1283/FeltBoardFX/issues/151724\n"
    )
    cls = _classify("151724", body=body)
    assert cls.ref == "gh:NousResearch/hermes-agent#issue-151724"
    assert cls.basis == "body-source"


def test_gh_hermes_number_uses_body_kind():
    body = "https://github.com/NousResearch/hermes-agent/pull/151633\n"
    cls = _classify("gh-hermes-151633", body=body)
    assert cls.ref == "gh:NousResearch/hermes-agent#pr-151633"
    assert cls.basis == "body-source"


def test_hermes_issues_number_uses_body_kind():
    body = "https://github.com/NousResearch/hermes-agent/issues/152263\n"
    cls = _classify("hermes-issues-152263", body=body)
    assert cls.ref == "gh:NousResearch/hermes-agent#issue-152263"
    assert cls.basis == "body-source"


def test_colon_hermes_variants_are_direct():
    assert _classify("hermes-pr:152669").ref == "gh:NousResearch/hermes-agent#pr-152669"
    assert _classify("hermes-issue:151673").ref == "gh:NousResearch/hermes-agent#issue-151673"


def test_watch_gh_number_with_pr_url():
    cls = _classify("watch-gh-163929", body="https://github.com/NousResearch/hermes-agent/pull/163929\n")
    assert cls.ref == "gh:NousResearch/hermes-agent#pr-163929"
    assert cls.basis == "body-source"


def test_watch_ghn_token_has_no_tracker_url():
    cls = _classify("watch-ghn-886435539985-20261206")
    assert cls.ref is None
    assert cls.reason == "watch-ghn-no-tracker-url"


# ---------------------------------------------------------------------------
# HN watchers
# ---------------------------------------------------------------------------


def test_watch_hn_numeric_plausible_id():
    cls = _classify("watch-hn-50760520")
    assert cls.ref == "hn:item-50760520"
    assert cls.basis in ("key", "body-source")


def test_watch_hn_overlong_number_is_not_an_item():
    # RSS/hash ids are not Hacker News item ids; do not mint a ref.
    cls = _classify("watch-hn-473832471922")
    assert cls.ref is None
    assert cls.reason == "watch-hn-not-an-item-id"


def test_watch_hn_hash_with_body_url():
    body = "Source: Hacker News\nLink: https://news.ycombinator.com/item?id=50760520\n"
    cls = _classify("watch-hn-00e9ccc11127", body=body)
    assert cls.ref == "hn:item-50760520"
    assert cls.basis == "body-source"


def test_watch_hn_hash_without_body_is_null():
    cls = _classify("watch-hn-00e9ccc11127")
    assert cls.ref is None
    assert cls.reason == "watch-hn-no-body-url"


# ---------------------------------------------------------------------------
# Migration: copy not move, idempotent, rollback scoped.
# ---------------------------------------------------------------------------


def _apply(conn, manifest):
    return backfill_external_ref(conn, apply=True, manifest_path=manifest)


def test_copy_not_move_and_idempotent(conn, tmp_path):
    _insert(conn, "t_1", "gh-151724", body=HERMES_BODY)
    _insert(conn, "t_2", "true-idempotency-key", external_ref="manual:x")
    manifest = tmp_path / "m.json"

    first = _apply(conn, manifest)
    assert first["applied"] == 1
    assert first["post_apply"]["to_update"] == 0

    # idempotency_key is preserved verbatim; external_ref carries the ref.
    row = conn.execute("SELECT idempotency_key, external_ref FROM tasks WHERE id='t_1'").fetchone()
    assert row[0] == "gh-151724"
    assert row[1] == "gh:NousResearch/hermes-agent#issue-151724"

    # Re-run changes nothing.
    second = _apply(conn, tmp_path / "m2.json")
    assert second["applied"] == 0
    assert second["post_apply"]["to_update"] == 0
    assert verify_external_ref(conn)["ok"] is True


def test_manual_override_is_a_conflict_not_a_write(conn, tmp_path):
    _insert(conn, "t_1", "gh-151724", body=HERMES_BODY, external_ref="manual:keep")
    result = _apply(conn, tmp_path / "m.json")
    assert result["conflict"] == 1
    assert result["applied"] == 0
    row = conn.execute("SELECT external_ref FROM tasks WHERE id='t_1'").fetchone()
    assert row[0] == "manual:keep"


def test_rollback_clears_only_manifest_rows_and_skips_edits(conn, tmp_path):
    _insert(conn, "t_1", "gh-151724", body=HERMES_BODY)
    _insert(
        conn,
        "t_2",
        "gh-151725",
        body="Fix something\n\nhttps://github.com/NousResearch/hermes-agent/issues/151725\n",
    )
    manifest = tmp_path / "m.json"
    _apply(conn, manifest)

    conn.execute("UPDATE tasks SET external_ref='manual:keep' WHERE id='t_2'")
    conn.commit()
    rb = rollback_external_ref(conn, manifest, apply=True)
    assert rb["cleared"] == 1
    skipped_ids = {s.get("id") if isinstance(s, dict) else s for s in rb["skipped"]}
    assert skipped_ids == {"t_2"}
    assert conn.execute("SELECT external_ref FROM tasks WHERE id='t_1'").fetchone()[0] is None
    assert conn.execute("SELECT external_ref FROM tasks WHERE id='t_2'").fetchone()[0] == "manual:keep"


def test_manifest_is_written_with_applied_rows(conn, tmp_path):
    _insert(conn, "t_1", "gh-151724", body=HERMES_BODY)
    manifest = tmp_path / "m.json"
    _apply(conn, manifest)
    data = json.loads(manifest.read_text())
    assert data["mode"] == "apply"
    assert data["counts"]["updated"] == 1
    assert data["rows"][0]["id"] == "t_1"
    assert data["rows"][0]["external_ref"] == "gh:NousResearch/hermes-agent#issue-151724"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_dry_apply_verify_rollback_cycle(tmp_path, capsys):
    from hermes_cli.kanban_external_ref_backfill import main

    db = tmp_path / "cli.db"
    kbc.init_db(db)
    with kbc.connect(db) as c:
        _insert(c, "t_1", "gh-151724", body=HERMES_BODY)
        _insert(c, "t_2", "true-idempotency-key")

    manifest = tmp_path / "m.json"

    assert main(["--db", str(db)]) == 0
    assert "to_update=1" in capsys.readouterr().out

    assert main(["--db", str(db), "--apply", "--manifest", str(manifest)]) == 0
    data = json.loads(manifest.read_text())
    assert data["counts"]["updated"] == 1

    assert main(["--db", str(db), "--verify"]) == 0
    assert "ok=True" in capsys.readouterr().out

    # Re-running the dry plan is a no-op.
    assert main(["--db", str(db)]) == 0
    assert "to_update=0" in capsys.readouterr().out

    assert main(["--db", str(db), "--rollback", str(manifest), "--apply"]) == 0
    assert "cleared=1" in capsys.readouterr().out

    # After rollback the row needs its copy again, so verification must fail.
    assert main(["--db", str(db), "--verify"]) == 1
    assert "missing=1" in capsys.readouterr().out

    assert main(["--db", str(db), "--apply", "--manifest", str(manifest)]) == 0
    assert main(["--db", str(db), "--verify"]) == 0
    assert "ok=True" in capsys.readouterr().out