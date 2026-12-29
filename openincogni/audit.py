"""Append-only activity log for account and automation events."""

from __future__ import annotations

import time
from typing import Any

from flask import has_request_context, request
from flask import current_app


def client_ip() -> str:
    if not has_request_context():
        return ''
    if current_app.config.get('TRUST_PROXY'):
        forwarded = request.headers.get('X-Forwarded-For', '')
        if forwarded:
            return forwarded.split(',')[0].strip()[:64]
    return (request.remote_addr or '')[:64]


def log_action(
    conn,
    user_id: int | None,
    action: str,
    detail: str = '',
    identity_id: str | None = None,
    ip: str | None = None,
) -> None:
    """Record an event. Never pass secrets or full letter bodies here."""
    try:
        conn.execute(
            'INSERT INTO audit_log(user_id, identity_id, action, detail, ip, created_at) VALUES(?,?,?,?,?,?)',
            (
                user_id,
                identity_id,
                str(action)[:80],
                str(detail or '')[:500],
                (client_ip() if ip is None else ip)[:64],
                time.time(),
            ),
        )
    except Exception:
        # Logging must never break the action it describes.
        pass


def recent_activity(conn, user_id: int, limit: int = 30) -> list[dict[str, Any]]:
    rows = conn.execute(
        'SELECT a.*, i.label AS identity_label FROM audit_log a '
        'LEFT JOIN identities i ON i.id = a.identity_id '
        'WHERE a.user_id = ? ORDER BY a.id DESC LIMIT ?',
        (user_id, limit),
    ).fetchall()
    return [dict(row) for row in rows]
