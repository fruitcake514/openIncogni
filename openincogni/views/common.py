"""Shared helpers for the web blueprints."""

from __future__ import annotations

from typing import Any

from flask import abort, flash, g

from .. import db


def truthy(value: Any) -> bool:
    return str(value or '').strip().lower() in ('1', 'true', 'yes', 'on')


def get_owned_identity(identity_id: str) -> dict[str, Any]:
    """Fetch an identity only if it belongs to the signed-in user. Anything else is a 404 (no IDOR, no leaks)."""
    row = db.get_db().execute(
        'SELECT * FROM identities WHERE id = ? AND user_id = ?', (identity_id, g.user['id'])
    ).fetchone()
    if not row:
        abort(404)
    return dict(row)


def flash_problem(problem: BaseException, prefix: str = '') -> None:
    text = str(problem) or type(problem).__name__
    flash((prefix + ' ' if prefix else '') + text, 'error')
