"""SQLite helpers. One short-lived connection per request/thread; WAL for concurrent jobs and web reads."""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from flask import g

SCHEMA_PATH = Path(__file__).with_name('schema.sql')


def connect(path: str | os.PathLike) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA busy_timeout=8000')
    return conn


def init_db(path: str | os.PathLike) -> None:
    conn = connect(path)
    try:
        conn.executescript(SCHEMA_PATH.read_text(encoding='utf-8'))
    finally:
        conn.close()
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def get_db() -> sqlite3.Connection:
    if 'db' not in g:
        from flask import current_app

        g.db = connect(current_app.config['DB_PATH'])
    return g.db


def close_db(_exc: BaseException | None = None) -> None:
    conn = g.pop('db', None)
    if conn is not None:
        conn.close()


def get_setting(conn: sqlite3.Connection, key: str, default: str = '') -> str:
    row = conn.execute('SELECT value FROM app_settings WHERE key = ?', (key,)).fetchone()
    return row['value'] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        'INSERT INTO app_settings(key, value) VALUES(?, ?) '
        'ON CONFLICT(key) DO UPDATE SET value = excluded.value',
        (key, value),
    )


@contextmanager
def immediate(conn: sqlite3.Connection):
    """Serialize a multi-statement write across threads/processes."""
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield conn
    except BaseException:
        conn.execute('ROLLBACK')
        raise
    else:
        conn.execute('COMMIT')


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def rows_to_dicts(rows) -> list[dict]:
    return [dict(row) for row in rows]


def now() -> float:
    return time.time()
