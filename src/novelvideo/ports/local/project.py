"""Local CE project port implementations."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite
from ulid import ULID

from novelvideo.ports.project import Principal, ProjectRecord
from novelvideo.shared.project_dirs import default_project_dirs
from novelvideo.utils.windows_paths import extended_windows_path


class ProjectLifecycleConflict(RuntimeError):
    def __init__(self, code: str = "project_lifecycle_conflict"):
        self.code = code
        super().__init__(code)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _local_username() -> str:
    return os.environ.get("ST_LOCAL_USERNAME", "").strip() or "local"


def _row_to_record(row: aiosqlite.Row) -> ProjectRecord:
    return ProjectRecord(
        id=str(row["id"]),
        owner_type=str(row["owner_type"]),
        owner_id=str(row["owner_id"]),
        owner_username=str(row["owner_username"]),
        name=str(row["name"]),
        home_node_id=str(row["home_node_id"]),
        output_dir=str(row["output_dir"]),
        state_dir=str(row["state_dir"]),
        runtime_dir=str(row["runtime_dir"]),
        status=str(row["status"]),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
        purged_at=str(row["purged_at"]) if row["purged_at"] else None,
    )


async def _fetchone(db: aiosqlite.Connection, sql: str, params: tuple = ()) -> aiosqlite.Row | None:
    cursor = await db.execute(sql, params)
    try:
        return await cursor.fetchone()
    finally:
        await cursor.close()


async def _fetchall(db: aiosqlite.Connection, sql: str, params: tuple = ()) -> list[aiosqlite.Row]:
    cursor = await db.execute(sql, params)
    try:
        return await cursor.fetchall()
    finally:
        await cursor.close()


class SQLiteProjectRegistry:
    """CE project registry backed by STATE_DIR/local/projects.db."""

    def __init__(self) -> None:
        self._schema_lock = asyncio.Lock()
        self._schema_ready = False

    def _db_path(self) -> Path:
        from novelvideo import config

        return Path(config.STATE_DIR) / "local" / "projects.db"

    async def _connect(self) -> aiosqlite.Connection:
        await self._ensure_schema()
        db = await aiosqlite.connect(self._db_path())
        db.row_factory = aiosqlite.Row
        return db

    async def _ensure_schema(self) -> None:
        if self._schema_ready:
            return
        async with self._schema_lock:
            if self._schema_ready:
                return
            path = self._db_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            db = await aiosqlite.connect(path)
            try:
                await db.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY,
                        applied_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS projects (
                        id TEXT PRIMARY KEY,
                        owner_type TEXT NOT NULL,
                        owner_id TEXT NOT NULL,
                        owner_username TEXT NOT NULL,
                        name TEXT NOT NULL,
                        home_node_id TEXT NOT NULL,
                        output_dir TEXT NOT NULL,
                        state_dir TEXT NOT NULL,
                        runtime_dir TEXT NOT NULL,
                        status TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        purged_at TEXT,
                        UNIQUE(owner_type, owner_id, name)
                    );

                    CREATE INDEX IF NOT EXISTS projects_owner_updated_idx
                        ON projects(owner_type, owner_id, updated_at DESC);
                    CREATE INDEX IF NOT EXISTS projects_status_updated_idx
                        ON projects(status, updated_at DESC);
                    CREATE INDEX IF NOT EXISTS projects_home_node_idx
                        ON projects(home_node_id);
                    CREATE TABLE IF NOT EXISTS project_lifecycle_claims (
                        project_id TEXT PRIMARY KEY,
                        token TEXT NOT NULL,
                        action TEXT NOT NULL,
                        expires_at REAL NOT NULL,
                        paths_json TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS purged_projects (
                        project_id TEXT PRIMARY KEY,
                        record_json TEXT NOT NULL,
                        paths_json TEXT NOT NULL
                    );
                    """
                )
                await db.execute(
                    """
                    INSERT OR IGNORE INTO schema_migrations(version, applied_at)
                    VALUES (1, ?), (2, ?)
                    """,
                    (_now_iso(), _now_iso()),
                )
                await db.commit()
            finally:
                await db.close()
            self._schema_ready = True

    async def get_project(self, project_id: str) -> ProjectRecord | None:
        if not project_id:
            return None
        db = await self._connect()
        try:
            row = await _fetchone(db, "SELECT * FROM projects WHERE id = ?", (project_id,))
        finally:
            await db.close()
        return _row_to_record(row) if row else None

    async def get_project_by_owner_name(
        self,
        owner_user_id: str,
        name: str,
    ) -> ProjectRecord | None:
        if owner_user_id != "local" or not name:
            return None
        db = await self._connect()
        try:
            row = await _fetchone(
                db,
                """
                SELECT * FROM projects
                WHERE owner_type = 'user' AND owner_id = 'local' AND name = ?
                  AND purged_at IS NULL
                """,
                (name,),
            )
        finally:
            await db.close()
        return _row_to_record(row) if row else None

    async def create_project(
        self,
        *,
        owner_user_id: str,
        owner_username: str,
        name: str,
        home_node_id: str | None = None,
        output_dir: str | None = None,
        state_dir: str | None = None,
        runtime_dir: str | None = None,
    ) -> ProjectRecord:
        if not owner_user_id or not name:
            raise ValueError("owner_user_id and name are required")
        owner_username = owner_username.strip() if owner_username else _local_username()
        default_output, default_state, default_runtime = default_project_dirs(owner_username, name)
        now = _now_iso()
        project_id = str(ULID())
        db = await self._connect()
        try:
            try:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute(
                    """
                    INSERT INTO projects (
                        id, owner_type, owner_id, owner_username, name, home_node_id,
                        output_dir, state_dir, runtime_dir, status, created_at, updated_at
                    )
                    VALUES (?, 'user', 'local', ?, ?, 'local', ?, ?, ?, 'active', ?, ?)
                    """,
                    (
                        project_id,
                        owner_username,
                        name,
                        output_dir or default_output,
                        state_dir or default_state,
                        runtime_dir or default_runtime,
                        now,
                        now,
                    ),
                )
                row = await _fetchone(
                    db,
                    "SELECT * FROM projects WHERE id = ?",
                    (project_id,),
                )
                await db.commit()
            except sqlite3.IntegrityError as exc:
                await db.rollback()
                raise ValueError(f"Project '{name}' already exists") from exc
            except Exception:
                await db.rollback()
                raise
        finally:
            await db.close()
        return _row_to_record(row)

    async def list_accessible_projects(
        self,
        principals: list[tuple[str, str]],
    ) -> list[ProjectRecord]:
        if ("user", "local") not in principals:
            return []
        db = await self._connect()
        try:
            rows = await _fetchall(
                db,
                """
                SELECT * FROM projects
                WHERE owner_type = 'user' AND owner_id = 'local'
                ORDER BY updated_at DESC
                """
            )
        finally:
            await db.close()
        return [_row_to_record(row) for row in rows]

    async def update_project_status(
        self,
        project_id: str,
        status: str,
        *,
        lifecycle_token: str | None = None,
    ) -> ProjectRecord | None:
        if not project_id:
            return None
        db = await self._connect()
        try:
            await db.execute("BEGIN IMMEDIATE")
            claim = await _fetchone(db, "SELECT * FROM project_lifecycle_claims WHERE project_id = ?", (project_id,))
            if claim is not None and (
                claim["token"] != lifecycle_token or claim["action"] != status or claim["expires_at"] <= time.time()
            ):
                raise ProjectLifecycleConflict()
            if lifecycle_token is not None and claim is None:
                raise ProjectLifecycleConflict()
            await db.execute(
                """
                UPDATE projects
                SET status = ?, updated_at = ?
                WHERE id = ? AND purged_at IS NULL
                """,
                (status, _now_iso(), project_id),
            )
            await db.commit()
            row = await _fetchone(db, "SELECT * FROM projects WHERE id = ?", (project_id,))
        finally:
            await db.close()
        return _row_to_record(row) if row else None

    async def get_purged_project(self, project_id: str) -> ProjectRecord | None:
        db = await self._connect()
        try:
            row = await _fetchone(db, "SELECT record_json FROM purged_projects WHERE project_id = ?", (project_id,))
            return ProjectRecord(**json.loads(row[0])) if row else None
        finally:
            await db.close()

    def _sync_registry(self):
        connection = sqlite3.connect(self._db_path(), timeout=10)
        connection.row_factory = sqlite3.Row
        return closing(connection)

    async def claim_lifecycle(self, project_id: str, action: str, paths: list[Path] | None = None) -> str:
        await self._ensure_schema()
        return await asyncio.to_thread(self._claim_lifecycle_sync, project_id, action, paths or [])

    def _claim_lifecycle_sync(self, project_id, action, paths) -> str:
        token = uuid.uuid4().hex
        with self._sync_registry() as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM purged_projects WHERE project_id = ?", (project_id,)).fetchone():
                raise ProjectLifecycleConflict("project_already_purged")
            row = db.execute("SELECT status FROM projects WHERE id = ?", (project_id,)).fetchone()
            if row is None or (action == "purge" and row["status"] != "deleted"):
                raise ProjectLifecycleConflict()
            prior = db.execute("SELECT * FROM project_lifecycle_claims WHERE project_id = ?", (project_id,)).fetchone()
            if prior is not None and prior["expires_at"] > time.time():
                raise ProjectLifecycleConflict()
            planned = [
                (str(path), str(path.with_name(f".{path.name}.purging-{project_id}-{token}")))
                for path in paths
            ]
            if prior is not None and prior["action"] == "purge":
                old_paths = self._claimed_paths(prior)
                if action == "purge":
                    planned = json.loads(prior["paths_json"])
                else:
                    self._restore_claimed_paths(old_paths)
            db.execute("""
                INSERT INTO project_lifecycle_claims VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    token=excluded.token, action=excluded.action, expires_at=excluded.expires_at,
                    paths_json=excluded.paths_json
            """, (project_id, token, action, time.time() + 300, json.dumps(planned)))
        return token

    @staticmethod
    def _claimed_paths(row) -> list[tuple[Path, Path]]:
        return [(Path(original), Path(isolated)) for original, isolated in json.loads(row["paths_json"])]

    @staticmethod
    def _restore_claimed_paths(paths) -> None:
        for original, isolated in reversed(paths):
            if isolated.exists():
                if original.exists():
                    raise ProjectLifecycleConflict()
                extended_windows_path(isolated).replace(extended_windows_path(original))

    @staticmethod
    def _require_lifecycle(db, project_id, token, action=None):
        row = db.execute("SELECT * FROM project_lifecycle_claims WHERE project_id = ?", (project_id,)).fetchone()
        if (row is None or row["token"] != token or row["expires_at"] <= time.time()
                or (action is not None and row["action"] != action)):
            raise ProjectLifecycleConflict()
        return row

    def isolate_purge(self, project_id: str, token: str) -> list[tuple[Path, Path]]:
        with self._sync_registry() as db, db:
            db.execute("BEGIN IMMEDIATE")
            claim = self._require_lifecycle(db, project_id, token, "purge")
            isolated_paths = []
            for original, isolated in self._claimed_paths(claim):
                if original.exists():
                    if isolated.exists():
                        raise ProjectLifecycleConflict()
                    extended_windows_path(original).replace(extended_windows_path(isolated))
                if isolated.exists():
                    isolated_paths.append((original, isolated))
            return isolated_paths

    def run_lifecycle_step(self, project_id, token, operation):
        with self._sync_registry() as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._require_lifecycle(db, project_id, token)
            return operation()

    async def release_lifecycle(self, project_id: str, token: str, *, restore: bool = False) -> None:
        await asyncio.to_thread(self._release_lifecycle_sync, project_id, token, restore)

    def _release_lifecycle_sync(self, project_id, token, restore) -> None:
        with self._sync_registry() as db, db:
            db.execute("BEGIN IMMEDIATE")
            claim = db.execute("SELECT * FROM project_lifecycle_claims WHERE project_id = ?", (project_id,)).fetchone()
            if claim is None or claim["token"] != token or claim["expires_at"] <= time.time():
                return
            if restore:
                self._restore_claimed_paths(self._claimed_paths(claim))
            db.execute("DELETE FROM project_lifecycle_claims WHERE project_id = ? AND token = ?", (project_id, token))

    async def commit_purge(self, project_id: str, token: str) -> ProjectRecord:
        return await asyncio.to_thread(self._commit_purge_sync, project_id, token)

    def _commit_purge_sync(self, project_id, token) -> ProjectRecord:
        with self._sync_registry() as db, db:
            db.execute("BEGIN IMMEDIATE")
            claim = self._require_lifecycle(db, project_id, token, "purge")
            row = db.execute("SELECT * FROM projects WHERE id = ? AND status = 'deleted'", (project_id,)).fetchone()
            if row is None or any(original.exists() for original, _ in self._claimed_paths(claim)):
                raise ProjectLifecycleConflict()
            now = _now_iso()
            record = replace(_row_to_record(row), updated_at=now, purged_at=now)
            db.execute("INSERT INTO purged_projects VALUES (?, ?, ?)",
                       (project_id, json.dumps(asdict(record)), claim["paths_json"]))
            db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            db.execute("DELETE FROM project_lifecycle_claims WHERE project_id = ? AND token = ?", (project_id, token))
        return record

    async def cleanup_purged_project(self, project_id: str) -> None:
        await asyncio.to_thread(self._cleanup_purged_project_sync, project_id)

    def _cleanup_purged_project_sync(self, project_id) -> None:
        with self._sync_registry() as db:
            marker = db.execute("SELECT paths_json FROM purged_projects WHERE project_id = ?", (project_id,)).fetchone()
            if marker is None:
                return
            for _, isolated in self._claimed_paths(marker):
                try:
                    shutil.rmtree(extended_windows_path(isolated))
                except FileNotFoundError:
                    pass
            with db:
                db.execute("UPDATE purged_projects SET paths_json = '[]' WHERE project_id = ?", (project_id,))

    async def mark_project_purged(self, project_id: str) -> ProjectRecord | None:
        if not project_id:
            return None
        now = _now_iso()
        db = await self._connect()
        try:
            await db.execute("BEGIN IMMEDIATE")
            if await _fetchone(db, "SELECT 1 FROM project_lifecycle_claims WHERE project_id = ?", (project_id,)):
                raise ProjectLifecycleConflict()
            row = await _fetchone(db, "SELECT * FROM projects WHERE id = ?", (project_id,))
            if row is None:
                return None
            record = replace(_row_to_record(row), status="deleted", updated_at=now, purged_at=now)
            await db.execute("INSERT INTO purged_projects VALUES (?, ?, '[]')", (project_id, json.dumps(asdict(record))))
            await db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            await db.commit()
        finally:
            await db.close()
        return record

    async def delete_uncommitted_project(self, project_id: str) -> None:
        if not project_id:
            return None
        db = await self._connect()
        try:
            await db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            await db.commit()
        finally:
            await db.close()
        return None

    async def delete_project_home(self, project_id: str) -> None:
        return None

    async def resolve_username_by_user_id(self, user_id: str) -> str | None:
        return _local_username() if user_id == "local" else None

    async def resolve_user_id_by_username(self, username: str) -> str | None:
        return "local" if username else None


FileProjectRegistry = SQLiteProjectRegistry


class AllowAllProjectAccess:
    async def resolve_requester_principals(self, user_id: str) -> list[Principal]:
        return [Principal("user", "local")] if user_id else []

    async def effective_project_role(
        self,
        project: ProjectRecord,
        principals: list[Principal],
    ) -> str | None:
        return "owner"

    async def effective_project_role_by_id(
        self,
        project_id: str,
        principals: list[Principal],
    ) -> str | None:
        return "owner"

    async def count_project_task_eligible_users(
        self,
        *,
        project_id: str,
        owner_type: str,
        owner_id: str,
    ) -> int:
        return 1
