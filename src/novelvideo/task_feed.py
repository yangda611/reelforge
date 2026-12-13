"""Persistent task feed written in the same SQLite transaction as task state."""

import json
import sqlite3


_FIELDS = """
task_key task_id task_type queue_kind project_id requester_user_id owner_username
project_name username project episode beat_num status progress current_task
result_json error logs_json created_at updated_at completed_at expires_at
""".split()


def _payload(prefix: str) -> str:
    args = ", ".join(f"'{column}', {prefix}.{column}" for column in _FIELDS)
    return f"json_object({args})"


def initialize(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task_feed_events (
            version INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            task_key TEXT NOT NULL,
            task_id TEXT NOT NULL,
            event TEXT NOT NULL,
            payload TEXT,
            recorded_at INTEGER NOT NULL DEFAULT (unixepoch())
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS task_feed_project_version
        ON task_feed_events(project_id, version)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS task_feed_run_version
        ON task_feed_events(project_id, task_key, task_id, version)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task_feed_live (
            task_key TEXT PRIMARY KEY,
            version INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task_feed_watermarks (
            project_id TEXT PRIMARY KEY,
            version INTEGER NOT NULL,
            replay_floor INTEGER NOT NULL DEFAULT 0
        )
    """)
    for verb in ("INSERT", "UPDATE"):
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS task_feed_{verb.lower()}
            AFTER {verb} ON task_states WHEN NEW.project_id <> '' BEGIN
                INSERT INTO task_feed_events(project_id, task_key, task_id, event, payload)
                VALUES (NEW.project_id, NEW.task_key, NEW.task_id, 'task_updated', {_payload('NEW')});
                INSERT INTO task_feed_live(task_key, version)
                VALUES(NEW.task_key, last_insert_rowid())
                ON CONFLICT(task_key) DO UPDATE SET version = excluded.version;
                INSERT INTO task_feed_watermarks(project_id, version)
                VALUES(NEW.project_id, (SELECT version FROM task_feed_live WHERE task_key = NEW.task_key))
                ON CONFLICT(project_id) DO UPDATE SET version = excluded.version;
            END
        """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS task_feed_delete
        AFTER DELETE ON task_states WHEN OLD.project_id <> '' BEGIN
            INSERT INTO task_feed_events(project_id, task_key, task_id, event)
            VALUES (OLD.project_id, OLD.task_key, OLD.task_id,
                    CASE WHEN julianday(OLD.expires_at) <= julianday('now')
                         THEN 'expired' ELSE 'cleared' END);
            INSERT INTO task_feed_watermarks(project_id, version)
            VALUES(OLD.project_id, last_insert_rowid())
            ON CONFLICT(project_id) DO UPDATE SET version = excluded.version;
            DELETE FROM task_feed_live WHERE task_key = OLD.task_key;
        END
    """)
    # Existing task slots receive their initial versions through the same trigger.
    conn.execute("""
        UPDATE task_states SET status = status WHERE project_id <> ''
        AND task_key NOT IN (SELECT task_key FROM task_feed_live)
    """)


_EXPIRED = "expires_at IS NOT NULL AND julianday(expires_at) <= julianday('now')"
_RETENTION = "recorded_at < unixepoch() - 3600"


def collect(conn: sqlite3.Connection, project_id: str) -> None:
    expired = conn.execute(
        f"SELECT 1 FROM task_states WHERE project_id = ? AND {_EXPIRED} LIMIT 1",
        (project_id,),
    ).fetchone()
    old = conn.execute(
        f"SELECT MAX(version) FROM task_feed_events WHERE project_id = ? AND {_RETENTION}",
        (project_id,),
    ).fetchone()[0]
    if not expired and old is None:
        return
    conn.execute("BEGIN IMMEDIATE")
    if expired:
        conn.execute(f"DELETE FROM task_states WHERE project_id = ? AND {_EXPIRED}", (project_id,))
    if old is not None:
        conn.execute(
            "UPDATE task_feed_watermarks SET replay_floor = MAX(replay_floor, ?) WHERE project_id = ?",
            (old, project_id),
        )
        conn.execute(
            f"DELETE FROM task_feed_events WHERE project_id = ? AND version <= ? AND {_RETENTION}",
            (project_id, old),
        )
    conn.commit()


def watermarks(conn: sqlite3.Connection, project_id: str) -> tuple[int, int]:
    row = conn.execute(
        "SELECT version, replay_floor FROM task_feed_watermarks WHERE project_id = ?",
        (project_id,),
    ).fetchone()
    return (row[0], row[1]) if row else (0, 0)


def snapshot(
    conn: sqlite3.Connection, project_id: str, *, task_key: str | None = None, task_id: str | None = None,
) -> list:
    filters = ["t.project_id = ?"]
    args = [project_id]
    if task_key is not None:
        filters.append("t.task_key = ?")
        args.append(task_key)
    if task_id is not None:
        filters.append("t.task_id = ?")
        args.append(task_id)
    return conn.execute(
        "SELECT t.*, live.version FROM task_states t JOIN task_feed_live live "
        "ON t.task_key = live.task_key WHERE " + " AND ".join(filters)
        + " ORDER BY live.version DESC",
        args,
    ).fetchall()


def changes(
    conn: sqlite3.Connection, project_id: str, *,
    after: int, task_key: str | None, task_id: str | None,
) -> list:
    filters = ["project_id = ?", "version > ?"]
    args = [project_id, after]
    if task_key is not None:
        filters.append("task_key = ?")
        args.append(task_key)
    if task_id is not None:
        filters.append("task_id = ?")
        args.append(task_id)
    return conn.execute(
        "SELECT * FROM task_feed_events WHERE " + " AND ".join(filters)
        + " ORDER BY version LIMIT 256",
        args,
    ).fetchall()


def last_run_event(conn: sqlite3.Connection, project_id: str, task_key: str, task_id: str | None):
    query = "SELECT * FROM task_feed_events WHERE project_id = ? AND task_key = ?"
    args = [project_id, task_key]
    if task_id is not None:
        query += " AND task_id = ?"
        args.append(task_id)
    return conn.execute(query + " ORDER BY version DESC LIMIT 1", args).fetchone()


def event_state(event) -> dict:
    return {**json.loads(event["payload"]), "version": event["version"]}
