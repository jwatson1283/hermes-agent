"""external_ref: migration, normalization, and the create/edit/list/read surface.

The acceptance-critical part is the read side: ``external_ref`` must survive
``kanban show --json`` and the ``kanban_list`` tool payload, or a schema-only
change ships a column no consumer can see.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_output as out


@pytest.fixture
def conn(tmp_path):
    db = tmp_path / "extref.db"
    kbc.init_db(db)
    with kbc.connect(db) as c:
        yield c


def _row(conn, task_id):
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    assert row is not None
    return dict(row)


def _last_event_payload(conn, task_id, kind):
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind=? "
        "ORDER BY id DESC LIMIT 1",
        (task_id, kind),
    ).fetchone()
    assert row is not None, f"no {kind} event for {task_id}"
    return json.loads(row[0])


# ---------------------------------------------------------------------------
# Normalizer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("gh:O/R#ISSUE-1", "gh:O/R#issue-1"),          # kind lowercased, ids kept
        ("gh:o/r#pr-7", "gh:o/r#pr-7"),
        ("gh:o/r#advisory-GHSA-1", "gh:o/r#advisory-GHSA-1"),
        ("linear:ENG-123", "linear:ENG-123"),
        ("jira:PROJ-9", "jira:PROJ-9"),
        ("url:https://example.com/a/b", "url:https://example.com/a/b"),
        ("  gh:o/r#issue-1  ", "gh:o/r#issue-1"),      # surrounding whitespace
        ("", None),
        ("   ", None),
        (None, None),
    ],
)
def test_normalize_accepts(raw, expected):
    assert kb.normalize_external_ref(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "https://github.com/o/r/pull/1",          # bare URL: use url:<href>
        "http://example.com/x",
        "hermes-issue-150890",                    # legacy key grammar, no provider
        "gh-o/r#issue-1",                         # legacy 'gh-N' style, not a ref
        "gh:o/r#issue-",                          # empty id
        "gh:o/r#ISSUE-1 2",                       # internal whitespace
        "not a ref at all",
        "gh:o/r#issue-" + "x" * 600,              # over MAX_LEN (512)
        "x" * 513,                                # over MAX_LEN, no provider
    ],
)
def test_normalize_rejects(bad):
    with pytest.raises(ValueError):
        kb.normalize_external_ref(bad)


def test_normalize_accepts_max_length_boundary():
    ref = "url:" + "x" * 508  # 512 chars total, the cap
    assert len(ref) == 512
    assert kb.normalize_external_ref(ref) == ref


# ---------------------------------------------------------------------------
# Schema: migration up/down
# ---------------------------------------------------------------------------


def test_migration_adds_column_and_index_and_down_removes_them(conn):
    before = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    a = kb.create_task(conn, title="a", external_ref="gh:o/r#issue-1")
    kb.create_task(conn, title="b", external_ref="gh:o/r#pr-2")
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == before + 2
    assert _row(conn, a)["external_ref"] == "gh:o/r#issue-1"

    # Ordered down: DROP INDEX first, then DROP COLUMN (SQLite refuses the
    # latter while an index still references the column).
    conn.execute("DROP INDEX IF EXISTS idx_tasks_external_ref")
    conn.execute("ALTER TABLE tasks DROP COLUMN external_ref")

    cols = [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]
    assert "external_ref" not in cols
    assert conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='index' "
        "AND name='idx_tasks_external_ref'").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == before + 2
    # Other columns and data survive the drop.
    assert conn.execute("SELECT title FROM tasks WHERE title='a'").fetchone()[0] == "a"


def test_upgrade_on_legacy_board_adds_column_index_and_keeps_rows(tmp_path):
    """A board created before the migration must gain the column without loss."""
    db = tmp_path / "legacy.db"
    legacy = sqlite3.connect(str(db))
    legacy.execute("""CREATE TABLE tasks (
        id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT, assignee TEXT,
        status TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0,
        created_by TEXT, created_at INTEGER NOT NULL, started_at INTEGER,
        completed_at INTEGER, workspace_kind TEXT NOT NULL DEFAULT 'scratch',
        workspace_path TEXT, branch_name TEXT, project_id TEXT, claim_lock TEXT,
        claim_expires INTEGER, tenant TEXT, result TEXT, idempotency_key TEXT,
        consecutive_failures INTEGER NOT NULL DEFAULT 0, worker_pid INTEGER,
        last_failure_error TEXT, max_runtime_seconds INTEGER,
        last_heartbeat_at INTEGER, current_run_id INTEGER,
        workflow_template_id TEXT, current_step_key TEXT, skills TEXT,
        model_override TEXT, provider_override TEXT, reasoning_effort TEXT,
        max_retries INTEGER, goal_mode INTEGER, goal_max_turns INTEGER,
        session_id TEXT, block_kind TEXT, block_recurrences INTEGER,
        completion_contract TEXT, worker_started_at INTEGER
    )""")
    legacy.execute(
        "INSERT INTO tasks (id, title, status, idempotency_key, created_at) "
        "VALUES ('old1', 'old one', 'ready', 'k1', 1), "
        "('old2', 'old two', 'ready', 'k2', 2)")
    legacy.commit()
    legacy.close()

    with kbc.connect(db) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]
        assert cols[-1] == "external_ref"
        assert conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='index' "
            "AND name='idx_tasks_external_ref'").fetchone()[0] == 1
        # Rows and idempotency_key untouched by the additive migration.
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 2
        assert [r[0] for r in conn.execute(
            "SELECT idempotency_key FROM tasks ORDER BY id")] == ["k1", "k2"]
        assert conn.execute(
            "SELECT external_ref FROM tasks WHERE id='old1'").fetchone()[0] is None


def test_legacy_row_without_column_reads_as_null(tmp_path):
    """A row written before the migration must still read back cleanly."""
    db = tmp_path / "pre.db"
    kbc.init_db(db)
    with kbc.connect(db) as conn:
        t = kb.create_task(conn, title="old-shape", idempotency_key="k-old")
        assert kb.get_task(conn, t) is not None

    with kbc.connect(db) as conn:
        conn.execute("DROP INDEX IF EXISTS idx_tasks_external_ref")
        conn.execute("ALTER TABLE tasks DROP COLUMN external_ref")
        conn.execute(
            "INSERT INTO tasks (id, title, status, idempotency_key, created_at) "
            "VALUES ('legacy-1', 'pre-migration', 'ready', 'k-legacy', 0)")
        conn.commit()
        # Re-open runs the additive migration.

    with kbc.connect(db) as conn:
        task = kb.get_task(conn, "legacy-1")
        assert task is not None
        assert task.external_ref is None
        assert task.idempotency_key == "k-legacy"


# ---------------------------------------------------------------------------
# Write path: create / edit, and the two-column semantics
# ---------------------------------------------------------------------------


def test_create_stores_normalized_ref_and_empty_is_null(conn):
    t1 = kb.create_task(conn, title="one", external_ref="  gh:O/R#ISSUE-1  ")
    assert _row(conn, t1)["external_ref"] == "gh:O/R#issue-1"
    t2 = kb.create_task(conn, title="two")
    assert _row(conn, t2)["external_ref"] is None
    t3 = kb.create_task(conn, title="three", external_ref="")
    assert _row(conn, t3)["external_ref"] is None
    t4 = kb.create_task(conn, title="four", external_ref="linear:ENG-123")
    assert _row(conn, t4)["external_ref"] == "linear:ENG-123"


def test_two_cards_may_share_one_ref(conn):
    a = kb.create_task(conn, title="split-a", external_ref="gh:o/r#issue-9")
    b = kb.create_task(conn, title="split-b", external_ref="gh:o/r#issue-9")
    assert a != b
    assert len(kb.list_tasks(conn, external_ref="gh:o/r#issue-9")) == 2


def test_idempotency_key_semantics_preserved(conn):
    # Key still dedupes regardless of ref, and ref is never derived from it.
    a = kb.create_task(conn, title="dedupe", idempotency_key="k-1",
                       external_ref="gh:o/r#issue-1")
    b = kb.create_task(conn, title="dedupe-again", idempotency_key="k-1",
                       external_ref="gh:o/r#pr-2")
    assert a == b

    c = kb.create_task(conn, title="key-only", idempotency_key="k-2")
    assert _row(conn, c)["external_ref"] is None

    d = kb.create_task(conn, title="ref-only", external_ref="gh:o/r#issue-2")
    assert _row(conn, d)["idempotency_key"] is None


def test_edit_sets_clears_and_rejects_bad_ref(conn):
    t = kb.create_task(conn, title="edit-me")
    assert kb.edit_task(conn, t, external_ref="gh:o/r#issue-5") is True
    assert _row(conn, t)["external_ref"] == "gh:o/r#issue-5"

    # "" clears; unrelated edits leave it alone; bad refs raise.
    assert kb.edit_task(conn, t, external_ref="") is True
    assert _row(conn, t)["external_ref"] is None

    assert kb.edit_task(conn, t, title="renamed") is True
    assert _row(conn, t)["external_ref"] is None
    with pytest.raises(ValueError):
        kb.edit_task(conn, t, external_ref="hermes-issue-1")

    assert kb.edit_task(conn, t, clear_external_ref=True) is True
    assert _row(conn, t)["external_ref"] is None


def test_edit_records_external_ref_in_event(conn):
    t = kb.create_task(conn, title="audited")
    kb.edit_task(conn, t, external_ref="gh:o/r#issue-3")
    assert _last_event_payload(conn, t, "edited")["fields"] == ["external_ref"]


def test_external_ref_independent_of_idempotency_key_on_disk(conn):
    t = kb.create_task(conn, title="both", idempotency_key="k-both",
                       external_ref="gh:o/r#issue-4")
    row = _row(conn, t)
    assert row["idempotency_key"] == "k-both"
    assert row["external_ref"] == "gh:o/r#issue-4"


# ---------------------------------------------------------------------------
# Read path: filters and serialization
# ---------------------------------------------------------------------------


def test_list_exact_prefix_and_case_insensitive_filters(conn):
    t = kb.create_task(conn, title="a", external_ref="gh:O/R#issue-1")
    kb.create_task(conn, title="b", external_ref="gh:o/r#pr-7")

    assert [r.id for r in kb.list_tasks(conn, external_ref="gh:o/r#issue-1")] == [t]
    # COLLATE NOCASE: plain '=' against a NOCASE column matches any casing.
    assert [r.id for r in kb.list_tasks(conn, external_ref="GH:O/R#ISSUE-1")] == [t]
    assert {r.id for r in kb.list_tasks(conn, external_ref_prefix="gh:o/r#")} == {
        t, kb.list_tasks(conn, external_ref="gh:o/r#pr-7")[0].id}
    assert [r.id for r in kb.list_tasks(conn, external_ref_prefix="gh:o/r#pr-")] == [
        kb.list_tasks(conn, external_ref="gh:o/r#pr-7")[0].id]
    # Empty string is "no filter", not a silent zero-row match on NULL.
    assert kb.list_tasks(conn, external_ref="") == kb.list_tasks(conn)
    assert kb.list_tasks(conn, external_ref_prefix="gh:nobody/#") == []


def test_list_prefix_escapes_like_metacharacters(conn):
    # The prefix must match the literal '%' and '_' in the stored value, and
    # the escaped wildcards must not over-match other rows.
    t = kb.create_task(conn, title="pct", external_ref="url:a%b_c")
    other = kb.create_task(conn, title="other", external_ref="url:axc")
    assert [r.id for r in kb.list_tasks(conn, external_ref_prefix="url:a%")] == [t]
    assert [r.id for r in kb.list_tasks(conn, external_ref_prefix="url:a_")] == []
    # '_' as a wildcard would have matched 'url:a%b_c' too, so this only
    # proves escaping when the literal underscore is in the prefix instead.
    u = kb.create_task(conn, title="us", external_ref="url:a_b%c")
    assert [r.id for r in kb.list_tasks(conn, external_ref_prefix="url:a_")] == [u]
    assert [r.id for r in kb.list_tasks(conn, external_ref_prefix="url:ax")] == [other]


def test_list_uses_the_index(conn):
    kb.create_task(conn, title="i", external_ref="gh:o/r#issue-1")
    for sql in (
        "SELECT id FROM tasks WHERE external_ref = 'gh:o/r#issue-1'",
        "SELECT id FROM tasks WHERE external_ref LIKE 'gh:o/r#%'",
    ):
        plan = conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
        assert any("idx_tasks_external_ref" in row[-1] for row in plan), (sql, plan)
        assert not any("SCAN tasks" in row[-1] for row in plan), (sql, plan)


def test_show_json_and_tool_summary_expose_external_ref(conn):
    t = kb.create_task(conn, title="serializable",
                       external_ref="gh:o/r#issue-8")
    task = kb.get_task(conn, t)
    assert "external_ref" in out._task_to_dict(task)
    assert out._task_to_dict(task)["external_ref"] == "gh:o/r#issue-8"

    # The tool path has its own allowlist; without this the column would be
    # invisible to kanban_list --json and to workers.
    from tools.kanban_tools import _TASK_SUMMARY_FIELDS, _task_summary_dict
    assert "external_ref" in _TASK_SUMMARY_FIELDS
    summary = _task_summary_dict(kb, conn, task)
    assert summary["external_ref"] == "gh:o/r#issue-8"


def test_created_payload_echoes_external_ref(conn):
    t = kb.create_task(conn, title="echo", external_ref="gh:o/r#pr-12")
    assert _last_event_payload(conn, t, "created")["external_ref"] == "gh:o/r#pr-12"