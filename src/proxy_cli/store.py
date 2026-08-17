"""Persistent registry of published services (SQLite).

SQLite is used instead of a hand-edited JSON/YAML file because it gives
atomic writes and real uniqueness constraints: two services can never claim the
same domain + path prefix, even if two `proxy add` runs race each other.

The database is the single source of truth. Nginx configuration is always fully
regenerated from it, so the files on disk can be thrown away and rebuilt with
`proxy sync` at any time.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .errors import ProxyError
from .models import Service

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS services (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL UNIQUE,
    container     TEXT    NOT NULL,
    port          INTEGER NOT NULL CHECK (port BETWEEN 1 AND 65535),
    domain        TEXT    NOT NULL,
    path_prefix   TEXT    NOT NULL DEFAULT '/',
    strip_prefix  INTEGER NOT NULL DEFAULT 0,
    websocket     INTEGER NOT NULL DEFAULT 0,
    tls_mode      TEXT    NOT NULL DEFAULT 'none',
    force_https   INTEGER NOT NULL DEFAULT 1,
    max_body_size TEXT    NOT NULL DEFAULT '50m',
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL,
    UNIQUE (domain, path_prefix)
);

CREATE INDEX IF NOT EXISTS idx_services_domain ON services (domain);
CREATE INDEX IF NOT EXISTS idx_services_container ON services (container);
"""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Store:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._migrate()

    def _migrate(self) -> None:
        with self._conn:
            self._conn.executescript(SCHEMA)
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # ------------------------------------------------------------------ read
    def all(self) -> list[Service]:
        rows = self._conn.execute(
            "SELECT * FROM services ORDER BY domain, LENGTH(path_prefix), name"
        ).fetchall()
        return [Service.from_row(row) for row in rows]

    def get(self, name: str) -> Service | None:
        row = self._conn.execute(
            "SELECT * FROM services WHERE name = ?", (name,)
        ).fetchone()
        return Service.from_row(row) if row else None

    def by_domain(self, domain: str) -> list[Service]:
        rows = self._conn.execute(
            "SELECT * FROM services WHERE domain = ? ORDER BY created_at", (domain,)
        ).fetchall()
        return [Service.from_row(row) for row in rows]

    def by_container(self, container: str) -> list[Service]:
        rows = self._conn.execute(
            "SELECT * FROM services WHERE container = ? ORDER BY name", (container,)
        ).fetchall()
        return [Service.from_row(row) for row in rows]

    def route_owner(self, domain: str, path_prefix: str) -> Service | None:
        row = self._conn.execute(
            "SELECT * FROM services WHERE domain = ? AND path_prefix = ?",
            (domain, path_prefix),
        ).fetchone()
        return Service.from_row(row) if row else None

    # ----------------------------------------------------------------- write
    def upsert(self, service: Service) -> Service:
        now = _now()
        existing = self.get(service.name)
        created = existing.created_at if existing else now
        record = service.with_updates(created_at=created, updated_at=now)
        try:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO services (
                        name, container, port, domain, path_prefix, strip_prefix,
                        websocket, tls_mode, force_https, max_body_size,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (name) DO UPDATE SET
                        container     = excluded.container,
                        port          = excluded.port,
                        domain        = excluded.domain,
                        path_prefix   = excluded.path_prefix,
                        strip_prefix  = excluded.strip_prefix,
                        websocket     = excluded.websocket,
                        tls_mode      = excluded.tls_mode,
                        force_https   = excluded.force_https,
                        max_body_size = excluded.max_body_size,
                        updated_at    = excluded.updated_at
                    """,
                    (
                        record.name,
                        record.container,
                        record.port,
                        record.domain,
                        record.path_prefix,
                        int(record.strip_prefix),
                        int(record.websocket),
                        record.tls_mode,
                        int(record.force_https),
                        record.max_body_size,
                        record.created_at,
                        record.updated_at,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            if "domain" in str(exc):
                owner = self.route_owner(record.domain, record.path_prefix)
                owner_name = owner.name if owner else "another service"
                raise ProxyError(
                    f"route {record.domain}{record.path_prefix} is already "
                    f"published by '{owner_name}'"
                ) from exc
            raise ProxyError(f"could not save service: {exc}") from exc
        return record

    def set_tls(self, name: str, tls_mode: str, force_https: bool) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE services SET tls_mode = ?, force_https = ?, updated_at = ? "
                "WHERE name = ?",
                (tls_mode, int(force_https), _now(), name),
            )

    def delete(self, name: str) -> bool:
        with self._conn:
            cursor = self._conn.execute("DELETE FROM services WHERE name = ?", (name,))
        return cursor.rowcount > 0

    def close(self) -> None:
        self._conn.close()
