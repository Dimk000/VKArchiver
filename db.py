from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class ArchiveDB:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS dialogs (
                dialog_id TEXT PRIMARY KEY,
                name TEXT,
                html_dir TEXT,
                own_ids TEXT,
                last_scanned_at TEXT
            );

            CREATE TABLE IF NOT EXISTS media (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dialog_id TEXT NOT NULL,
                media_type TEXT NOT NULL,
                vk_id TEXT NOT NULL,
                owner_id TEXT DEFAULT '',
                is_own INTEGER DEFAULT 1,
                url TEXT NOT NULL,
                msg_date TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                tried_accounts TEXT DEFAULT '',
                external_url TEXT,
                file_path TEXT,
                file_size INTEGER,
                sha256 TEXT,
                error TEXT,
                updated_at TEXT,
                UNIQUE(dialog_id, media_type, vk_id)
            );

            CREATE INDEX IF NOT EXISTS idx_media_query
                ON media(dialog_id, media_type, status, is_own);
            CREATE INDEX IF NOT EXISTS idx_media_sha
                ON media(dialog_id, media_type, sha256);
            """
        )
        self.conn.commit()

    def upsert_dialog(self, dialog_id: str, name: str, html_dir: Path, own_ids: list[str]) -> None:
        self.conn.execute(
            """
            INSERT INTO dialogs(dialog_id, name, html_dir, own_ids, last_scanned_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(dialog_id) DO UPDATE SET
                name = COALESCE(NULLIF(excluded.name, ''), dialogs.name),
                html_dir = excluded.html_dir,
                own_ids = excluded.own_ids,
                last_scanned_at = excluded.last_scanned_at
            """,
            (dialog_id, name, str(html_dir), ",".join(own_ids), utc_now()),
        )
        self.conn.commit()

    def upsert_media_batch(self, rows: list[tuple[Any, ...]]) -> int:
        if not rows:
            return 0
        now = utc_now()
        payload = [(*r, now) for r in rows]
        self.conn.executemany(
            """
            INSERT INTO media(
                dialog_id, media_type, vk_id, owner_id, is_own, url, msg_date, status, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dialog_id, media_type, vk_id) DO UPDATE SET
                msg_date = CASE
                    WHEN excluded.msg_date IS NOT NULL
                         AND (media.msg_date IS NULL OR excluded.msg_date < media.msg_date)
                    THEN excluded.msg_date
                    ELSE media.msg_date
                END,
                url = CASE
                    WHEN media.status != 'done' THEN excluded.url
                    ELSE media.url
                END,
                is_own = MAX(media.is_own, excluded.is_own),
                owner_id = CASE
                    WHEN media.owner_id = '' THEN excluded.owner_id
                    ELSE media.owner_id
                END,
                status = CASE
                    WHEN media.status = 'skipped_other_video' AND excluded.is_own = 1 THEN 'pending'
                    ELSE media.status
                END,
                updated_at = excluded.updated_at
            """,
            payload,
        )
        self.conn.commit()
        return len(rows)

    def get_queue(
        self,
        dialog_id: str,
        media_type: str,
        statuses: tuple[str, ...],
        owner_id: str | None = None,
        only_own: bool = True,
        limit: int = 0,
    ) -> list[sqlite3.Row]:
        placeholders = ",".join("?" for _ in statuses)
        sql = f"""
            SELECT * FROM media
            WHERE dialog_id = ? AND media_type = ? AND status IN ({placeholders})
        """
        params: list[Any] = [dialog_id, media_type, *statuses]
        if only_own and media_type == "video":
            sql += " AND is_own = 1"
        if owner_id:
            sql += " AND owner_id = ?"
            params.append(owner_id)
        sql += " ORDER BY msg_date DESC NULLS LAST, id ASC"
        if limit > 0:
            sql += " LIMIT ?"
            params.append(limit)
        return list(self.conn.execute(sql, params).fetchall())

    def mark_upgrade_pending(self, row_ids: list[int]) -> int:
        if not row_ids:
            return 0
        now = utc_now()
        self.conn.executemany(
            "UPDATE media SET status = 'upgrade_pending', error = NULL, updated_at = ? WHERE id = ?",
            [(now, rid) for rid in row_ids],
        )
        self.conn.commit()
        return len(row_ids)

    def mark_done(
        self,
        row_id: int,
        file_path: str | None,
        file_size: int | None,
        sha256: str | None = None,
        note: str | None = None,
    ) -> None:
        self.conn.execute(
            """
            UPDATE media
            SET status = 'done', file_path = ?, file_size = ?, sha256 = COALESCE(?, sha256),
                error = ?, updated_at = ?
            WHERE id = ?
            """,
            (file_path, file_size, sha256, note, utc_now(), row_id),
        )
        self.conn.commit()

    def mark_status(
        self,
        row_id: int,
        status: str,
        error: str | None = None,
        tried_accounts: str | None = None,
        external_url: str | None = None,
    ) -> None:
        self.conn.execute(
            """
            UPDATE media
            SET status = ?,
                error = ?,
                tried_accounts = COALESCE(?, tried_accounts),
                external_url = COALESCE(?, external_url),
                updated_at = ?
            WHERE id = ?
            """,
            (status, error, tried_accounts, external_url, utc_now(), row_id),
        )
        self.conn.commit()

    def adopt_records(
        self, dialog_id: str, media_type: str, mapping: dict[str, tuple[str | None, int | None, str | None]]
    ) -> int:
        if not mapping:
            return 0
        now = utc_now()
        rows = self.conn.execute(
            "SELECT id, vk_id, status FROM media WHERE dialog_id = ? AND media_type = ?",
            (dialog_id, media_type),
        ).fetchall()
        batch = []
        for r in rows:
            key = r["vk_id"].lower()
            if key in mapping and r["status"] != "done":
                fp, sz, sha = mapping[key]
                batch.append((fp, sz, sha, now, r["id"]))
        if batch:
            self.conn.executemany(
                """
                UPDATE media
                SET status = 'done', file_path = COALESCE(?, file_path),
                    file_size = COALESCE(?, file_size), sha256 = COALESCE(?, sha256),
                    error = NULL, updated_at = ?
                WHERE id = ?
                """,
                batch,
            )
            self.conn.commit()
        return len(batch)

    def get_stats(self, dialog_id: str | None = None) -> list[sqlite3.Row]:
        if dialog_id:
            return list(
                self.conn.execute(
                    """
                    SELECT dialog_id, media_type, status, COUNT(*) AS cnt,
                           COALESCE(SUM(file_size), 0) AS total_bytes
                    FROM media
                    WHERE dialog_id = ?
                    GROUP BY dialog_id, media_type, status
                    ORDER BY dialog_id, media_type, cnt DESC
                    """,
                    (dialog_id,),
                ).fetchall()
            )
        return list(
            self.conn.execute(
                """
                SELECT dialog_id, media_type, status, COUNT(*) AS cnt,
                       COALESCE(SUM(file_size), 0) AS total_bytes
                FROM media
                GROUP BY dialog_id, media_type, status
                ORDER BY dialog_id, media_type, cnt DESC
                """
            ).fetchall()
        )