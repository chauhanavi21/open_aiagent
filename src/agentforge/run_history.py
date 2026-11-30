"""Durable company-run progress. Each worker owns a renewable lease on its unfinished runs."""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4

LEASE_SECONDS = 8
PAGE_SIZE = 20


class RunConflict(ValueError):
    """The same request key was used for a different run."""


class RunQueueFull(Exception):
    pass


class RunTask(NamedTuple):
    key: str
    role: str
    title: str
    needs: tuple[str, ...]
    document: str = ""


class RunHistory:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self._path, self._clock = path, clock
        self._owner = uuid4().hex
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS company_runs (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    mission TEXT NOT NULL,
                    folder TEXT UNIQUE,
                    status TEXT NOT NULL CHECK(status IN ('queued','running','completed','failed','interrupted')),
                    created_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL,
                    revision INTEGER NOT NULL DEFAULT 0,
                    report_file TEXT,
                    request_key TEXT UNIQUE,
                    owner TEXT NOT NULL,
                    lease_until REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS company_runs_created ON company_runs(created_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS company_runs_active ON company_runs(owner, lease_until)
                    WHERE status IN ('queued','running');
                CREATE TABLE IF NOT EXISTS company_run_tasks (
                    run_id TEXT NOT NULL REFERENCES company_runs(id),
                    position INTEGER NOT NULL,
                    key TEXT NOT NULL,
                    role TEXT NOT NULL,
                    title TEXT NOT NULL,
                    document TEXT NOT NULL,
                    needs TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('queued','running','completed','failed','interrupted','skipped')),
                    started_at REAL,
                    finished_at REAL,
                    file TEXT,
                    brain TEXT,
                    degraded INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (run_id, key)
                );
            """)

    @contextmanager
    def _connect(self, *, write: bool = False, snapshot: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self._path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                elif snapshot:
                    db.execute("BEGIN")
                yield db
        finally:
            db.close()

    def enqueue(self, run_id: str, name: str, mission: str, tasks: Sequence[RunTask],
                request_key: str | None, max_pending: int) -> tuple[str, bool]:
        """Return the run ID and whether the caller needs to schedule it."""
        with self._connect(write=True) as db:
            now = self._clock()
            self._interrupt(db, now)
            if request_key is not None:
                previous = db.execute("SELECT id, name, mission FROM company_runs WHERE request_key=?", (request_key,)).fetchone()
                if previous:
                    if (previous["name"], previous["mission"]) != (name, mission):
                        raise RunConflict("This request key belongs to another company run.")
                    return previous["id"], False
            count = db.execute("SELECT COUNT(*) FROM company_runs WHERE status IN ('queued','running')").fetchone()[0]
            if count >= max_pending:
                raise RunQueueFull("The company run queue is full. Try again when a run finishes.")
            db.execute("""INSERT INTO company_runs
                (id,name,mission,status,created_at,request_key,owner,lease_until)
                VALUES (?,?,?,'queued',?,?,?,?)""",
                (run_id, name, mission, now, request_key, self._owner, now + LEASE_SECONDS))
            db.executemany("""INSERT INTO company_run_tasks (run_id,position,key,role,title,document,needs,status)
                VALUES (?,?,?,?,?,?,?,'queued')""",
                [(run_id, i, task.key, task.role, task.title, task.document, json.dumps(task.needs)) for i, task in enumerate(tasks)])
        return run_id, True

    def start(self, run_id: str, folder: str) -> bool:
        with self._connect(write=True) as db:
            now = self._clock()
            return bool(db.execute("""UPDATE company_runs SET status='running', folder=?, started_at=?, revision=revision+1
                WHERE id=? AND owner=? AND status='queued' AND lease_until>?""",
                (folder, now, run_id, self._owner, now)).rowcount)

    def update_task(self, run_id: str, key: str, status: str, *, file: str | None = None,
                    brain: str | None = None, degraded: bool = False) -> bool:
        expected = "queued" if status == "running" else "running"
        with self._connect(write=True) as db:
            now = self._clock()
            changed = db.execute("""UPDATE company_run_tasks SET status=?,
                started_at=CASE WHEN ?='running' THEN COALESCE(started_at, ?) ELSE started_at END,
                finished_at=CASE WHEN ?='running' THEN NULL ELSE ? END, file=?, brain=COALESCE(?, brain), degraded=MAX(degraded, ?)
                WHERE run_id=? AND key=? AND (status=? OR (status='running' AND ?='running')) AND EXISTS (
                    SELECT 1 FROM company_runs WHERE id=? AND owner=? AND status='running' AND lease_until>?)""",
                (status, status, now, status, now, file, brain, int(degraded), run_id, key, expected, status,
                 run_id, self._owner, now)).rowcount
            if changed:
                db.execute("UPDATE company_runs SET revision=revision+1 WHERE id=?", (run_id,))
            return bool(changed)

    def finish(self, run_id: str, report_file: str | None = None, *, failed: bool = False) -> bool:
        with self._connect(write=True) as db:
            now = self._clock()
            status = "failed" if failed or not report_file else "completed"
            changed = db.execute("""UPDATE company_runs SET status=?, report_file=?, finished_at=?, revision=revision+1
                WHERE id=? AND owner=? AND status IN ('queued','running') AND lease_until>?
                  AND (?='failed' OR NOT EXISTS (SELECT 1 FROM company_run_tasks WHERE run_id=? AND status!='completed'))""",
                (status, report_file, now, run_id, self._owner, now, status, run_id)).rowcount
            if changed and status == "failed":
                db.execute("""UPDATE company_run_tasks SET status=CASE WHEN status='running' THEN 'failed' ELSE 'skipped' END,
                    finished_at=? WHERE run_id=? AND status IN ('queued','running')""", (now, run_id))
            return bool(changed)

    @staticmethod
    def _interrupt(db: sqlite3.Connection, now: float, owner: str | None = None) -> None:
        db.execute("""UPDATE company_run_tasks SET status=CASE WHEN status='running' THEN 'interrupted' ELSE 'skipped' END,
            finished_at=? WHERE status IN ('queued','running') AND run_id IN (
                SELECT id FROM company_runs WHERE status IN ('queued','running') AND (lease_until<=? OR owner=?))""",
            (now, now, owner))
        db.execute("""UPDATE company_runs SET status='interrupted', finished_at=?, revision=revision+1
            WHERE status IN ('queued','running') AND (lease_until<=? OR owner=?)""", (now, now, owner))

    def heartbeat(self) -> None:
        with self._connect(write=True) as db:
            now = self._clock()
            self._interrupt(db, now)
            db.execute("UPDATE company_runs SET lease_until=? WHERE owner=? AND status IN ('queued','running')",
                       (now + LEASE_SECONDS, self._owner))

    def interrupt_owned(self) -> None:
        with self._connect(write=True) as db:
            self._interrupt(db, self._clock(), self._owner)

    def list(self, offset: int = 0) -> dict:
        with self._connect() as db:
            rows = db.execute("""SELECT id, name, mission, status, created_at, finished_at, revision FROM company_runs
                ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?""", (PAGE_SIZE + 1, offset)).fetchall()
        return {"runs": [dict(row) for row in rows[:PAGE_SIZE]], "more": len(rows) > PAGE_SIZE}

    def get(self, run_id: str) -> dict | None:
        with self._connect(snapshot=True) as db:
            row = db.execute("""SELECT id, name, mission, folder, status, created_at, started_at, finished_at,
                revision, report_file FROM company_runs WHERE id=?""", (run_id,)).fetchone()
            if row is None:
                return None
            tasks = db.execute("""SELECT key, role, title, document, needs, status, started_at, finished_at, file, brain, degraded
                FROM company_run_tasks WHERE run_id=? ORDER BY position""", (run_id,)).fetchall()
        return {**row, "tasks": [{**task, "needs": json.loads(task["needs"]), "degraded": bool(task["degraded"])} for task in tasks]}

    def document(self, run_id: str, key: str) -> str | None:
        with self._connect() as db:
            if key == "report":
                row = db.execute("SELECT report_file FROM company_runs WHERE id=?", (run_id,)).fetchone()
            else:
                row = db.execute("SELECT file FROM company_run_tasks WHERE run_id=? AND key=? AND status='completed'", (run_id, key)).fetchone()
        return row[0] if row else None
