"""SQLite storage for monitored toys and bot settings."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import threading
from typing import Optional


@dataclass
class MonitoredToy:
    chat_id: int
    toy_id: str
    name: str
    branch: Optional[str]
    last_status: str
    is_available: bool
    last_checked_at: Optional[str]
    created_at: str


@dataclass
class BorrowedToy:
    chat_id: int
    toy_id: str
    name: str
    branch: Optional[str]
    due_date: Optional[str]
    due_manual: bool
    notified_stages: str
    created_at: str
    updated_at: str

    @property
    def notified(self) -> set[str]:
        return {stage for stage in (self.notified_stages or "").split(",") if stage}


class ToyStore:
    def __init__(self, db_path: Path) -> None:
        self._path = db_path
        self._lock = threading.Lock()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS monitored_toys (
                        chat_id INTEGER NOT NULL,
                        toy_id TEXT NOT NULL,
                        name TEXT NOT NULL,
                        branch TEXT,
                        last_status TEXT,
                        is_available INTEGER NOT NULL DEFAULT 0,
                        last_checked_at TEXT,
                        created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                        PRIMARY KEY (chat_id, toy_id)
                    )
                    """
                )
                try:
                    conn.execute("ALTER TABLE monitored_toys ADD COLUMN branch TEXT")
                except sqlite3.OperationalError:
                    pass
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS chat_settings (
                        chat_id INTEGER PRIMARY KEY,
                        interval_minutes INTEGER NOT NULL DEFAULT 120,
                        default_branch TEXT
                    )
                    """
                )
                try:
                    conn.execute("ALTER TABLE chat_settings ADD COLUMN default_branch TEXT")
                except sqlite3.OperationalError:
                    pass
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS borrowed_toys (
                        chat_id INTEGER NOT NULL,
                        toy_id TEXT NOT NULL,
                        name TEXT NOT NULL,
                        branch TEXT,
                        due_date TEXT,
                        due_manual INTEGER NOT NULL DEFAULT 0,
                        notified_stages TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                        updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                        PRIMARY KEY (chat_id, toy_id)
                    )
                    """
                )
                try:
                    conn.execute(
                        "ALTER TABLE borrowed_toys ADD COLUMN due_manual INTEGER NOT NULL DEFAULT 0"
                    )
                except sqlite3.OperationalError:
                    pass
                conn.commit()
            finally:
                conn.close()

    async def add_toy(
        self,
        chat_id: int,
        toy_id: str,
        name: str,
        branch: str,
        last_status: str,
        is_available: bool,
    ) -> None:
        await asyncio.to_thread(
            self._add_toy_sync, chat_id, toy_id.upper(), name, branch, last_status, is_available
        )

    def _add_toy_sync(
        self,
        chat_id: int,
        toy_id: str,
        name: str,
        branch: str,
        last_status: str,
        is_available: bool,
    ) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO monitored_toys (chat_id, toy_id, name, branch, last_status, is_available, last_checked_at)
                    VALUES (?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
                    ON CONFLICT(chat_id, toy_id) DO UPDATE SET
                        name = excluded.name,
                        branch = excluded.branch,
                        last_status = excluded.last_status,
                        is_available = excluded.is_available,
                        last_checked_at = datetime('now', 'localtime')
                    """,
                    (chat_id, toy_id, name, branch, last_status, 1 if is_available else 0),
                )
                conn.commit()
            finally:
                conn.close()

    async def remove_toy(self, chat_id: int, toy_id: str) -> bool:
        return await asyncio.to_thread(self._remove_toy_sync, chat_id, toy_id.upper())

    def _remove_toy_sync(self, chat_id: int, toy_id: str) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "DELETE FROM monitored_toys WHERE chat_id = ? AND toy_id = ?",
                    (chat_id, toy_id),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    async def get_toys_for_chat(self, chat_id: int) -> list[MonitoredToy]:
        return await asyncio.to_thread(self._get_toys_for_chat_sync, chat_id)

    def _get_toys_for_chat_sync(self, chat_id: int) -> list[MonitoredToy]:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    SELECT chat_id, toy_id, name, branch, last_status, is_available, last_checked_at, created_at
                    FROM monitored_toys
                    WHERE chat_id = ?
                    ORDER BY created_at ASC
                    """,
                    (chat_id,),
                )
                rows = cur.fetchall()
                return [
                    MonitoredToy(
                        chat_id=row["chat_id"],
                        toy_id=row["toy_id"],
                        name=row["name"],
                        branch=row["branch"] or "",
                        last_status=row["last_status"] or "",
                        is_available=bool(row["is_available"]),
                        last_checked_at=row["last_checked_at"],
                        created_at=row["created_at"],
                    )
                    for row in rows
                ]
            finally:
                conn.close()

    async def get_all_toys(self) -> list[MonitoredToy]:
        return await asyncio.to_thread(self._get_all_toys_sync)

    def _get_all_toys_sync(self) -> list[MonitoredToy]:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    SELECT chat_id, toy_id, name, branch, last_status, is_available, last_checked_at, created_at
                    FROM monitored_toys
                    ORDER BY chat_id, created_at ASC
                    """
                )
                rows = cur.fetchall()
                return [
                    MonitoredToy(
                        chat_id=row["chat_id"],
                        toy_id=row["toy_id"],
                        name=row["name"],
                        branch=row["branch"] or "",
                        last_status=row["last_status"] or "",
                        is_available=bool(row["is_available"]),
                        last_checked_at=row["last_checked_at"],
                        created_at=row["created_at"],
                    )
                    for row in rows
                ]
            finally:
                conn.close()

    async def update_toy_status(
        self,
        chat_id: int,
        toy_id: str,
        last_status: str,
        is_available: bool,
    ) -> None:
        await asyncio.to_thread(
            self._update_toy_status_sync,
            chat_id,
            toy_id.upper(),
            last_status,
            is_available,
        )

    def _update_toy_status_sync(
        self,
        chat_id: int,
        toy_id: str,
        last_status: str,
        is_available: bool,
    ) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    UPDATE monitored_toys
                    SET last_status = ?, is_available = ?, last_checked_at = datetime('now', 'localtime')
                    WHERE chat_id = ? AND toy_id = ?
                    """,
                    (last_status, 1 if is_available else 0, chat_id, toy_id),
                )
                conn.commit()
            finally:
                conn.close()

    async def get_interval(self, chat_id: int, default: int = 120) -> int:
        return await asyncio.to_thread(self._get_interval_sync, chat_id, default)

    def _get_interval_sync(self, chat_id: int, default: int) -> int:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "SELECT interval_minutes FROM chat_settings WHERE chat_id = ?",
                    (chat_id,),
                )
                row = cur.fetchone()
                if row and row["interval_minutes"] is not None:
                    return int(row["interval_minutes"])
                return default
            finally:
                conn.close()

    async def set_interval(self, chat_id: int, minutes: int) -> None:
        await asyncio.to_thread(self._set_interval_sync, chat_id, minutes)

    def _set_interval_sync(self, chat_id: int, minutes: int) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO chat_settings (chat_id, interval_minutes)
                    VALUES (?, ?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        interval_minutes = excluded.interval_minutes
                    """,
                    (chat_id, minutes),
                )
                conn.commit()
            finally:
                conn.close()

    async def get_default_branch(self, chat_id: int) -> str | None:
        return await asyncio.to_thread(self._get_default_branch_sync, chat_id)

    def _get_default_branch_sync(self, chat_id: int) -> str | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT default_branch FROM chat_settings WHERE chat_id = ?",
                    (chat_id,),
                ).fetchone()
                if row and row["default_branch"]:
                    return str(row["default_branch"])
                return None
            finally:
                conn.close()

    async def set_default_branch(
        self, chat_id: int, branch: str | None, default_interval: int = 120
    ) -> None:
        await asyncio.to_thread(
            self._set_default_branch_sync, chat_id, branch, default_interval
        )

    def _set_default_branch_sync(
        self, chat_id: int, branch: str | None, default_interval: int
    ) -> None:
        value = branch or None
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO chat_settings (chat_id, interval_minutes, default_branch)
                    VALUES (?, ?, ?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        default_branch = excluded.default_branch
                    """,
                    (chat_id, default_interval, value),
                )
                conn.commit()
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Borrowed toys / return due dates
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_borrowed(row: sqlite3.Row) -> BorrowedToy:
        return BorrowedToy(
            chat_id=row["chat_id"],
            toy_id=row["toy_id"],
            name=row["name"],
            branch=row["branch"] or "",
            due_date=row["due_date"],
            due_manual=bool(row["due_manual"]),
            notified_stages=row["notified_stages"] or "",
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def upsert_borrowed_toy(
        self,
        chat_id: int,
        toy_id: str,
        name: str,
        branch: str,
        due_date: Optional[str],
        manual_due: Optional[bool] = None,
    ) -> bool:
        """Insert or update a borrowed toy.

        ``manual_due`` controls where the due date comes from:
        - ``True``: a user-specified date, which is never overwritten by the site.
        - ``False``: a date read from the site.
        - ``None``: refresh; keep a manual date, otherwise use ``due_date``.

        Returns True when the due date changed.
        """
        return await asyncio.to_thread(
            self._upsert_borrowed_toy_sync,
            chat_id,
            toy_id.upper(),
            name,
            branch,
            due_date,
            manual_due,
        )

    def _upsert_borrowed_toy_sync(
        self,
        chat_id: int,
        toy_id: str,
        name: str,
        branch: str,
        due_date: Optional[str],
        manual_due: Optional[bool],
    ) -> bool:
        due_date = due_date or None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT due_date, due_manual, notified_stages FROM borrowed_toys WHERE chat_id = ? AND toy_id = ?",
                    (chat_id, toy_id),
                ).fetchone()
                if row is None:
                    conn.execute(
                        """
                        INSERT INTO borrowed_toys
                            (chat_id, toy_id, name, branch, due_date, due_manual)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (chat_id, toy_id, name, branch, due_date, 1 if manual_due else 0),
                    )
                    changed = True
                else:
                    was_manual = bool(row["due_manual"])
                    if manual_due is True:
                        effective_due = due_date
                        is_manual = True
                    elif manual_due is False:
                        effective_due = due_date
                        is_manual = False
                    else:
                        effective_due = row["due_date"] if was_manual else due_date
                        is_manual = was_manual
                    changed = (row["due_date"] or "") != (effective_due or "")
                    stages = "" if changed else (row["notified_stages"] or "")
                    conn.execute(
                        """
                        UPDATE borrowed_toys
                        SET name = ?, branch = ?, due_date = ?, due_manual = ?, notified_stages = ?,
                            updated_at = datetime('now', 'localtime')
                        WHERE chat_id = ? AND toy_id = ?
                        """,
                        (
                            name,
                            branch,
                            effective_due,
                            1 if is_manual else 0,
                            stages,
                            chat_id,
                            toy_id,
                        ),
                    )
                conn.commit()
                return changed
            finally:
                conn.close()

    async def get_borrowed_toys(self, chat_id: int) -> list[BorrowedToy]:
        return await asyncio.to_thread(self._get_borrowed_toys_sync, chat_id)

    def _get_borrowed_toys_sync(self, chat_id: int) -> list[BorrowedToy]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT chat_id, toy_id, name, branch, due_date, due_manual, notified_stages,
                           created_at, updated_at
                    FROM borrowed_toys
                    WHERE chat_id = ?
                    ORDER BY due_date IS NULL, due_date ASC, created_at ASC
                    """,
                    (chat_id,),
                ).fetchall()
                return [self._row_to_borrowed(row) for row in rows]
            finally:
                conn.close()

    async def get_all_borrowed_toys(self) -> list[BorrowedToy]:
        return await asyncio.to_thread(self._get_all_borrowed_toys_sync)

    def _get_all_borrowed_toys_sync(self) -> list[BorrowedToy]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT chat_id, toy_id, name, branch, due_date, due_manual, notified_stages,
                           created_at, updated_at
                    FROM borrowed_toys
                    ORDER BY chat_id, due_date IS NULL, due_date ASC, created_at ASC
                    """
                ).fetchall()
                return [self._row_to_borrowed(row) for row in rows]
            finally:
                conn.close()

    async def remove_borrowed_toy(self, chat_id: int, toy_id: str) -> bool:
        return await asyncio.to_thread(self._remove_borrowed_toy_sync, chat_id, toy_id.upper())

    def _remove_borrowed_toy_sync(self, chat_id: int, toy_id: str) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "DELETE FROM borrowed_toys WHERE chat_id = ? AND toy_id = ?",
                    (chat_id, toy_id),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    async def mark_borrowed_notified(self, chat_id: int, toy_id: str, stage: str) -> bool:
        """Record that a reminder stage was sent. Returns True when newly added."""
        return await asyncio.to_thread(
            self._mark_borrowed_notified_sync, chat_id, toy_id.upper(), stage
        )

    def _mark_borrowed_notified_sync(self, chat_id: int, toy_id: str, stage: str) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT notified_stages FROM borrowed_toys WHERE chat_id = ? AND toy_id = ?",
                    (chat_id, toy_id),
                ).fetchone()
                if row is None:
                    return False
                stages = {s for s in (row["notified_stages"] or "").split(",") if s}
                if stage in stages:
                    return False
                stages.add(stage)
                conn.execute(
                    """
                    UPDATE borrowed_toys
                    SET notified_stages = ?, updated_at = datetime('now', 'localtime')
                    WHERE chat_id = ? AND toy_id = ?
                    """,
                    (",".join(sorted(stages)), chat_id, toy_id),
                )
                conn.commit()
                return True
            finally:
                conn.close()
