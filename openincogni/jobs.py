"""Persistent job queue, schedules and background workers.

Jobs live in SQLite so a restart never loses queued work.  A scheduler thread turns due schedules into
jobs; worker threads claim jobs atomically, run them (each in an app context with its own DB
connection), and retry failures with exponential backoff.  All state changes go through SQLite, so
several worker threads (and even several app processes sharing the same data folder) are safe.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

from . import audit, cron, db, engine_ctx, mailbox, services, stats
from .security import SlidingWindowLimiter

log = logging.getLogger('openincogni.jobs')

JOB_KINDS: dict[str, dict[str, Any]] = {
    'routine': {
        'label': 'Routine',
        'description': 'Refresh the broker list, write letters, form sheets and reminders; optionally read replies and send what is queued.',
        'options': ('limit', 'form_limit', 'refresh', 'read', 'send'),
        'icon': 'refresh',
    },
    'sync_inbox': {
        'label': 'Read mailbox',
        'description': 'Read matching broker replies from the mailbox and process them.',
        'options': (),
        'icon': 'inbox',
    },
    'send_queue': {
        'label': 'Send queued mail',
        'description': 'Send follow-ups and already-approved first letters that are waiting on the send page.',
        'options': ('limit',),
        'icon': 'send',
    },
    'prepare_letters': {
        'label': 'Write letters',
        'description': 'Write the next batch of first letters to eligible brokers.',
        'options': ('limit', 'match', 'everything', 'registered', 'kind'),
        'icon': 'file',
    },
    'prepare_forms': {
        'label': 'Write form sheets',
        'description': 'Write form request sheets for brokers that only take requests through a form.',
        'options': ('limit', 'match', 'registered', 'kind'),
        'icon': 'form',
    },
    'chase': {
        'label': 'Reminders and complaints',
        'description': 'Write reminders for brokers that went quiet and prepare complaint notes.',
        'options': (),
        'icon': 'clock',
    },
    'refresh_registry': {
        'label': 'Refresh broker list',
        'description': 'Fetch the latest public registries and reviewed lists for this identity.',
        'options': (),
        'icon': 'globe',
    },
}

ACTIVE_STATUSES = ('queued', 'running', 'retrying')
STATUS_LABELS = {
    'queued': 'Queued',
    'running': 'Running',
    'retrying': 'Retrying',
    'succeeded': 'Succeeded',
    'failed': 'Failed',
    'cancelled': 'Cancelled',
}

CRON_PRESETS = [
    ('Every hour', '0 * * * *'),
    ('Every 6 hours', '0 */6 * * *'),
    ('Every 12 hours', '0 */12 * * *'),
    ('Daily at 09:00', '0 9 * * *'),
    ('Daily at 18:00', '0 18 * * *'),
    ('Weekdays at 09:00', '0 9 * * 1-5'),
    ('Weekly (Monday 09:00)', '0 9 * * 1'),
]

# Serialises schedule enqueueing inside one process so two scheduler calls cannot advance the same
# schedule twice.  The database's unique dedupe index is the final guard across processes.
_schedule_lock = threading.Lock()


# ---------------------------------------------------------------------------------------------
# Job queue
# ---------------------------------------------------------------------------------------------

def _dumps(value: Any) -> str:
    return json.dumps(value or {}, ensure_ascii=False, separators=(',', ':'))


def _loads(text: str | None) -> dict[str, Any]:
    try:
        value = json.loads(text or '{}')
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def enqueue(
    conn,
    *,
    user_id: int,
    identity_id: str | None,
    kind: str,
    payload: dict[str, Any] | None = None,
    schedule_id: int | None = None,
    max_attempts: int = 3,
    backoff: int = 300,
    run_after: float | None = None,
    dedupe_key: str | None = None,
) -> int | None:
    """Add a job.  Returns the new job id, or None when an active job with the dedupe key exists."""
    if kind not in JOB_KINDS:
        raise services.ServiceError('Unknown job type.')
    now = time.time()
    # Stop a deduplicated job from being queued twice (the partial unique index enforces this too).
    if dedupe_key:
        row = conn.execute(
            "SELECT id FROM jobs WHERE dedupe_key = ? AND status IN ('queued', 'running', 'retrying')",
            (dedupe_key,),
        ).fetchone()
        if row:
            return None
    try:
        cur = conn.execute(
            'INSERT INTO jobs(user_id, identity_id, schedule_id, kind, payload, status, attempts, max_attempts, '
            'retry_backoff_seconds, run_after, dedupe_key, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            (user_id, identity_id, schedule_id, kind, _dumps(payload), 'queued', 0,
             max(1, int(1 if max_attempts in (None, '') else max_attempts)),
             max(1, int(60 if backoff in (None, '') else backoff)),
             now if run_after is None else float(run_after), dedupe_key, now),
        )
        return int(cur.lastrowid)
    except Exception as problem:
        if 'UNIQUE' in str(problem).upper():
            return None
        raise


def get_job(conn, job_id: int, user_id: int | None = None) -> dict[str, Any] | None:
    if user_id is None:
        row = conn.execute('SELECT * FROM jobs WHERE id = ?', (job_id,)).fetchone()
    else:
        row = conn.execute('SELECT * FROM jobs WHERE id = ? AND user_id = ?', (job_id, user_id)).fetchone()
    if not row:
        return None
    item = dict(row)
    item['payload'] = _loads(item.get('payload'))
    try:
        item['result'] = json.loads(item['result']) if item.get('result') else None
    except (TypeError, ValueError):
        item['result'] = None
    return item


def list_jobs(conn, user_id: int, *, identity_id: str | None = None, status: str = '', kind: str = '',
              limit: int = 50, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    where = ['j.user_id = ?']
    params: list[Any] = [user_id]
    if identity_id:
        where.append('j.identity_id = ?')
        params.append(identity_id)
    if status == 'active':
        where.append("j.status IN ('queued', 'running', 'retrying')")
    elif status:
        where.append('j.status = ?')
        params.append(status)
    if kind:
        where.append('j.kind = ?')
        params.append(kind)
    clause = ' AND '.join(where)
    total = conn.execute('SELECT COUNT(*) AS n FROM jobs j WHERE ' + clause, params).fetchone()['n']
    rows = conn.execute(
        'SELECT j.*, i.label AS identity_label, i.color AS identity_color FROM jobs j '
        'LEFT JOIN identities i ON i.id = j.identity_id WHERE ' + clause +
        ' ORDER BY j.id DESC LIMIT ? OFFSET ?',
        params + [max(1, min(int(limit), 200)), max(0, int(offset))],
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item['payload'] = _loads(item.get('payload'))
        try:
            item['result'] = json.loads(item['result']) if item.get('result') else None
        except (TypeError, ValueError):
            item['result'] = None
        out.append(item)
    return out, int(total)


def active_jobs(conn, user_id: int, identity_id: str | None = None) -> list[dict[str, Any]]:
    items, _ = list_jobs(conn, user_id, identity_id=identity_id, status='active', limit=100)
    return items


def recover_stuck_jobs(conn, now: float | None = None) -> int:
    """Jobs left 'running' by a crashed process are retried or failed on startup."""
    now = time.time() if now is None else now
    rows = conn.execute("SELECT * FROM jobs WHERE status = 'running'").fetchall()
    for row in rows:
        if row['attempts'] >= row['max_attempts']:
            conn.execute(
                "UPDATE jobs SET status = 'failed', finished_at = ?, last_error = ? WHERE id = ? AND status = 'running'",
                (now, 'Interrupted by a restart (attempt limit reached).', row['id']),
            )
        else:
            conn.execute(
                "UPDATE jobs SET status = 'retrying', run_after = ?, last_error = ? WHERE id = ? AND status = 'running'",
                (now, 'Interrupted by a restart; will try again.', row['id']),
            )
    return len(rows)


def claim_next(conn, now: float | None = None) -> dict[str, Any] | None:
    """Atomically take one due job and mark it running."""
    now = time.time() if now is None else now
    conn.execute('BEGIN IMMEDIATE')
    try:
        row = conn.execute(
            "SELECT * FROM jobs WHERE status IN ('queued', 'retrying') AND run_after <= ? ORDER BY run_after, id LIMIT 1",
            (now,),
        ).fetchone()
        if row is None:
            conn.execute('COMMIT')
            return None
        changed = conn.execute(
            "UPDATE jobs SET status = 'running', started_at = ?, attempts = attempts + 1, "
            "last_error = NULL, finished_at = NULL WHERE id = ? AND status IN ('queued', 'retrying')",
            (now, row['id']),
        ).rowcount
        conn.execute('COMMIT')
    except BaseException:
        try:
            conn.execute('ROLLBACK')
        except Exception:
            pass
        raise
    if not changed:
        return None
    job = dict(row)
    job['status'] = 'running'
    job['attempts'] = int(row['attempts']) + 1
    job['started_at'] = now
    job['payload'] = _loads(row['payload'])
    return job


def complete_job(conn, job_id: int, result: dict[str, Any] | None = None) -> None:
    conn.execute(
        "UPDATE jobs SET status = 'succeeded', finished_at = ?, result = ?, last_error = NULL WHERE id = ?",
        (time.time(), json.dumps(result or {}, ensure_ascii=False, default=str), job_id),
    )


def fail_job(conn, job: dict[str, Any], error: str, max_backoff: int = 3600) -> dict[str, Any]:
    """Record a failed attempt.  Returns {'status': ..., 'run_after': ...}."""
    now = time.time()
    attempts = int(job.get('attempts') or 0)
    max_attempts = int(job.get('max_attempts') or 1)
    error = (error or 'Unknown error')[:2000]
    if attempts >= max_attempts:
        conn.execute(
            "UPDATE jobs SET status = 'failed', finished_at = ?, last_error = ? WHERE id = ?",
            (now, error, job['id']),
        )
        return {'status': 'failed', 'run_after': None}
    base = max(1, int(job.get('retry_backoff_seconds') or 60))
    delay = min(max_backoff, base * (2 ** max(0, attempts - 1)))
    run_after = now + delay
    conn.execute(
        "UPDATE jobs SET status = 'retrying', run_after = ?, last_error = ? WHERE id = ?",
        (run_after, error, job['id']),
    )
    return {'status': 'retrying', 'run_after': run_after, 'delay': delay}


def cancel_job(conn, user_id: int, job_id: int) -> bool:
    row = conn.execute('SELECT * FROM jobs WHERE id = ? AND user_id = ?', (job_id, user_id)).fetchone()
    if not row:
        return False
    if row['status'] not in ('queued', 'retrying'):
        return False
    conn.execute(
        "UPDATE jobs SET status = 'cancelled', finished_at = ?, last_error = 'Cancelled before running.' WHERE id = ? AND status IN ('queued', 'retrying')",
        (time.time(), job_id),
    )
    return True


def retry_job(conn, user_id: int, job_id: int) -> bool:
    row = conn.execute('SELECT * FROM jobs WHERE id = ? AND user_id = ?', (job_id, user_id)).fetchone()
    if not row:
        return False
    if row['status'] not in ('failed', 'cancelled'):
        return False
    conn.execute(
        "UPDATE jobs SET status = 'queued', attempts = 0, run_after = ?, finished_at = NULL, last_error = NULL, result = NULL WHERE id = ?",
        (time.time(), job_id),
    )
    return True


def run_job_now(conn, user_id: int, job_id: int) -> bool:
    """Make a pending job due immediately (or re-queue a finished one)."""
    row = conn.execute('SELECT * FROM jobs WHERE id = ? AND user_id = ?', (job_id, user_id)).fetchone()
    if not row:
        return False
    if row['status'] in ('queued', 'retrying'):
        conn.execute("UPDATE jobs SET status = 'queued', run_after = ?, last_error = NULL WHERE id = ?", (time.time(), job_id))
        return True
    if row['status'] in ('failed', 'cancelled', 'succeeded'):
        conn.execute(
            "UPDATE jobs SET status = 'queued', attempts = 0, run_after = ?, finished_at = NULL, last_error = NULL, result = NULL WHERE id = ?",
            (time.time(), job_id),
        )
        return True
    return False


# ---------------------------------------------------------------------------------------------
# Job execution
# ---------------------------------------------------------------------------------------------

def _run_inbox(conn, box, identity: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Read the mailbox and record reply results.  Returns data for AI triage."""
    from . import triage

    identity_id = identity['id']
    found = services.op_inbox(identity_id, conn, box)
    captured = found.get('captured') or []
    for item in captured:
        services.record_reply_result(conn, identity['user_id'], identity_id, item['result'])
    result['replies'] = found.get('replies') if isinstance(found.get('replies'), (list, dict)) else found.get('replies')
    result['replies_read'] = len(captured)
    if found.get('missing'):
        result['notes'] = list(result.get('notes') or []) + [str(found['missing'])[:300]]
    audit.log_action(conn, identity['user_id'], 'inbox_synced',
                     str(len(captured)) + ' reply/replies processed', identity_id=identity_id, ip='worker')
    if captured:
        try:
            ai_result = triage.analyze_capture(conn, box, identity, captured)
            result['ai'] = ai_result
        except Exception as problem:  # AI must never break reply processing
            result['notes'] = list(result.get('notes') or []) + ['AI triage did not finish: ' + str(problem)[:200]]
    return result


def _send_limited(conn, box, identity: dict[str, Any], *, limit: int, explicit_accept: bool,
                  first_letters_allowed: bool, result: dict[str, Any]) -> dict[str, Any]:
    """Send queued mail while respecting the identity's daily limit and the first-letters warning."""
    from . import mailbox as _mailbox

    identity_id = identity['id']
    result.setdefault('sent', [])
    result.setdefault('refused', [])
    result.setdefault('bounced', [])
    sent_today = services.sent_today(conn, identity_id)
    remaining = int(identity.get('daily_send_limit') or 20) - sent_today
    if remaining <= 0:
        result['send_note'] = 'Daily send limit reached (' + str(identity.get('daily_send_limit') or 20) + '). Nothing was sent.'
        return result
    if not _mailbox.get_mailbox(conn, identity_id):
        result['send_note'] = 'No mailbox is configured for this identity.'
        return result
    try:
        if first_letters_allowed:
            outcome = services.op_send(identity_id, conn, box, limit=min(limit, remaining), accept_warning=explicit_accept)
        else:
            outcome = services.op_send_followups(identity_id, conn, box, limit=min(limit, remaining))
    except Exception as problem:
        result['send_note'] = 'Sending failed: ' + str(problem)[:300]
        return result
    services.record_sent_audit(conn, identity_id, outcome.get('sent', []), outcome.get('bounced', []))
    result['sent'] = outcome.get('sent', [])
    result['refused'] = outcome.get('refused', [])
    result['bounced'] = outcome.get('bounced', [])
    if outcome.get('held_new'):
        result['send_note'] = 'New first letters are waiting for you to confirm the first-use warning on the Send page.'
    if result.get('sent') or result.get('refused') or result.get('bounced'):
        audit.log_action(conn, identity['user_id'], 'queue_sent',
                         'sent ' + str(len(result.get('sent', []))) + ', bounced ' + str(len(result.get('bounced', []))) +
                         ', refused ' + str(len(result.get('refused', []))), identity_id=identity_id, ip='worker')
    return result


def execute_job(app, conn, job: dict[str, Any]) -> dict[str, Any]:
    """Run one claimed job.  Raises on failure (the worker records the error and retries)."""
    from . import triage

    kind = job['kind']
    if kind not in JOB_KINDS:
        raise services.ServiceError('Unknown job type: ' + str(kind))
    payload = job.get('payload') if isinstance(job.get('payload'), dict) else _loads(job.get('payload'))
    manual = bool(payload.get('manual'))
    identity_id = job.get('identity_id')
    if not identity_id:
        raise services.ServiceError('This job has no identity.')
    identity = services.get_identity(conn, identity_id)
    if not identity:
        raise services.ServiceError('The identity for this job no longer exists.')
    result: dict[str, Any] = {'kind': kind}
    if identity.get('paused') and not manual:
        result['skipped'] = 'Identity is paused.'
        return result
    BoxType = getattr(app, 'extensions', {}).get('openincogni', {}).get('secret_box')
    if BoxType is None:
        from .security import SecretBox

        BoxType = SecretBox(app.config['SECRET_KEY'])

    if kind == 'routine':
        limit = services._clean_limit(payload.get('limit'), 20)
        routine = services.op_routine(
            identity_id, limit=limit,
            refresh=bool(payload.get('refresh', True)),
            form_limit=services._clean_limit(payload.get('form_limit'), 10),
        )
        result.update(routine)
        if payload.get('read', True) and mailbox.get_mailbox(conn, identity_id):
            try:
                _run_inbox(conn, BoxType, identity, result)
            except Exception as problem:
                result['notes'] = list(result.get('notes') or []) + ['Mailbox not read: ' + (str(problem) or type(problem).__name__)[:200]]
        if payload.get('send', True) and identity.get('auto_send'):
            _send_limited(conn, BoxType, identity, limit=limit, explicit_accept=False,
                          first_letters_allowed=True, result=result)
        elif payload.get('send', True):
            result['send_note'] = 'Automatic sending is off for this identity; queued mail was left on the Send page.'
        return result

    if kind == 'sync_inbox':
        if not mailbox.get_mailbox(conn, identity_id):
            raise services.ServiceError('No mailbox is configured for this identity.')
        return _run_inbox(conn, BoxType, identity, result)

    if kind == 'send_queue':
        limit = services._clean_limit(payload.get('limit'), 20)
        _send_limited(conn, BoxType, identity, limit=limit, explicit_accept=False,
                      first_letters_allowed=True, result=result)
        return result

    if kind == 'prepare_letters':
        result.update(services.op_prepare_letters(
            identity_id,
            limit=payload.get('limit', 20),
            match=payload.get('match', ''),
            kind=payload.get('kind', ''),
            everything=bool(payload.get('everything')),
            registered=bool(payload.get('registered')),
        ))
        return result

    if kind == 'prepare_forms':
        result.update(services.op_prepare_forms(
            identity_id,
            limit=payload.get('limit', 10),
            match=payload.get('match', ''),
            kind=payload.get('kind', ''),
            registered=bool(payload.get('registered')),
        ))
        return result

    if kind == 'chase':
        result.update(services.op_chase(identity_id))
        return result

    if kind == 'refresh_registry':
        result.update(services.op_refresh_brokers(identity_id))
        return result

    raise services.ServiceError('Job type is not wired up: ' + str(kind))


# ---------------------------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------------------------

def _now() -> float:
    return time.time()


def create_schedule(conn, user_id: int, identity_id: str, data: dict[str, Any]) -> int:
    from flask import current_app

    kind = str(data.get('kind') or '').strip()
    if kind not in JOB_KINDS:
        raise services.ServiceError('Choose a valid job type for the schedule.')
    name = ' '.join(str(data.get('name') or '').split())[:80] or JOB_KINDS[kind]['label']
    try:
        expr = cron.validate(data.get('cron') or '')
        tz_name = str(data.get('timezone') or 'UTC')
        cron.timezone(tz_name)
    except cron.CronError as problem:
        raise services.ServiceError(str(problem)) from problem
    options = data.get('options') if isinstance(data.get('options'), dict) else {}
    options = {key: value for key, value in options.items() if key in JOB_KINDS[kind]['options'] and value not in (None, '')}
    try:
        max_attempts = int(3 if data.get('max_attempts') in (None, '') else data.get('max_attempts'))
        backoff = int(300 if data.get('retry_backoff_seconds') in (None, '') else data.get('retry_backoff_seconds'))
    except (TypeError, ValueError):
        raise services.ServiceError('Attempts and backoff must be numbers.')
    if not 1 <= max_attempts <= 10:
        raise services.ServiceError('Attempts must be a number between 1 and 10.')
    if not 30 <= backoff <= 86400:
        raise services.ServiceError('Backoff must be a number of seconds between 30 and 86400.')
    now = time.time()
    try:
        next_run = cron.next_after(expr, now, tz_name)
    except cron.CronError as problem:
        raise services.ServiceError(str(problem)) from problem
    cur = conn.execute(
        'INSERT INTO schedules(user_id, identity_id, name, kind, cron, timezone, enabled, options, max_attempts, '
        'retry_backoff_seconds, next_run_at, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (user_id, identity_id, name, kind, expr, tz_name, 1 if data.get('enabled', True) else 0,
         json.dumps(options, ensure_ascii=False), max_attempts, backoff, next_run, now, now),
    )
    return int(cur.lastrowid)


def ensure_default_schedules(conn, user_id: int, identity_id: str, timezone: str = 'UTC') -> None:
    """New identities get a daily routine and a six-hourly mailbox check."""
    try:
        cron.timezone(timezone)
    except cron.CronError:
        timezone = 'UTC'
    existing = conn.execute('SELECT COUNT(*) AS n FROM schedules WHERE identity_id = ?', (identity_id,)).fetchone()['n']
    if existing:
        return
    create_schedule(conn, user_id, identity_id, {
        'name': 'Daily routine', 'kind': 'routine', 'cron': '0 9 * * *', 'timezone': timezone,
        'options': {'limit': 20, 'refresh': True, 'read': True, 'send': True},
    })
    create_schedule(conn, user_id, identity_id, {
        'name': 'Read replies', 'kind': 'sync_inbox', 'cron': '0 */6 * * *', 'timezone': timezone,
    })


def get_schedule(conn, schedule_id: int, user_id: int | None = None) -> dict[str, Any] | None:
    if user_id is None:
        row = conn.execute('SELECT s.*, i.label AS identity_label, i.color AS identity_color FROM schedules s '
                           'LEFT JOIN identities i ON i.id = s.identity_id WHERE s.id = ?', (schedule_id,)).fetchone()
    else:
        row = conn.execute('SELECT s.*, i.label AS identity_label, i.color AS identity_color FROM schedules s '
                           'LEFT JOIN identities i ON i.id = s.identity_id WHERE s.id = ? AND s.user_id = ?',
                           (schedule_id, user_id)).fetchone()
    if not row:
        return None
    item = dict(row)
    item['options'] = _loads(item.get('options'))
    item['description'] = cron.describe(item['cron'])
    return item


def list_schedules(conn, user_id: int, identity_id: str | None = None) -> list[dict[str, Any]]:
    if identity_id:
        rows = conn.execute(
            'SELECT s.*, i.label AS identity_label, i.color AS identity_color FROM schedules s '
            'LEFT JOIN identities i ON i.id = s.identity_id WHERE s.user_id = ? AND s.identity_id = ? '
            'ORDER BY s.identity_id, s.id', (user_id, identity_id)).fetchall()
    else:
        rows = conn.execute(
            'SELECT s.*, i.label AS identity_label, i.color AS identity_color FROM schedules s '
            'LEFT JOIN identities i ON i.id = s.identity_id WHERE s.user_id = ? ORDER BY s.identity_id, s.id',
            (user_id,)).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item['options'] = _loads(item.get('options'))
        item['description'] = cron.describe(item['cron'])
        out.append(item)
    return out


def update_schedule(conn, user_id: int, schedule_id: int, data: dict[str, Any]) -> dict[str, Any]:
    existing = get_schedule(conn, schedule_id, user_id)
    if not existing:
        raise services.ServiceError('That schedule does not exist.')
    kind = existing['kind']
    fields: list[str] = []
    params: list[Any] = []
    if 'name' in data:
        name = ' '.join(str(data.get('name') or '').split())[:80] or JOB_KINDS[kind]['label']
        fields.append('name = ?')
        params.append(name)
    if 'cron' in data:
        try:
            expr = cron.validate(data.get('cron') or '')
        except cron.CronError as problem:
            raise services.ServiceError(str(problem)) from problem
        tz_name = str(data.get('timezone') or existing.get('timezone') or 'UTC')
        try:
            next_run = cron.next_after(expr, time.time(), tz_name)
        except cron.CronError as problem:
            raise services.ServiceError(str(problem)) from problem
        fields += ['cron = ?', 'timezone = ?', 'next_run_at = ?']
        params += [expr, tz_name, next_run]
    elif 'timezone' in data:
        tz_name = str(data.get('timezone') or 'UTC')
        try:
            next_run = cron.next_after(existing['cron'], time.time(), tz_name)
        except cron.CronError as problem:
            raise services.ServiceError(str(problem)) from problem
        fields += ['timezone = ?', 'next_run_at = ?']
        params += [tz_name, next_run]
    if 'enabled' in data:
        enabled = bool(data.get('enabled'))
        fields.append('enabled = ?')
        params.append(1 if enabled else 0)
        if enabled:
            tz_name = data.get('timezone') or existing.get('timezone') or 'UTC'
            try:
                next_run = cron.next_after(data.get('cron') or existing['cron'], time.time(), tz_name)
                fields.append('next_run_at = ?')
                params.append(next_run)
            except cron.CronError:
                pass
    if 'options' in data:
        options = data.get('options') if isinstance(data.get('options'), dict) else {}
        options = {key: value for key, value in options.items() if key in JOB_KINDS[kind]['options'] and value not in (None, '')}
        fields.append('options = ?')
        params.append(json.dumps(options, ensure_ascii=False))
    if 'max_attempts' in data:
        try:
            value = int(3 if data.get('max_attempts') in (None, '') else data.get('max_attempts'))
        except (TypeError, ValueError):
            raise services.ServiceError('Attempts must be a number between 1 and 10.')
        if not 1 <= value <= 10:
            raise services.ServiceError('Attempts must be a number between 1 and 10.')
        fields += ['max_attempts = ?']
        params.append(value)
    if 'retry_backoff_seconds' in data:
        try:
            value = int(300 if data.get('retry_backoff_seconds') in (None, '') else data.get('retry_backoff_seconds'))
        except (TypeError, ValueError):
            raise services.ServiceError('Backoff must be a number of seconds between 30 and 86400.')
        if not 30 <= value <= 86400:
            raise services.ServiceError('Backoff must be a number of seconds between 30 and 86400.')
        fields += ['retry_backoff_seconds = ?']
        params.append(value)
    if not fields:
        return existing
    fields.append('updated_at = ?')
    params.append(time.time())
    params += [schedule_id, user_id]
    conn.execute('UPDATE schedules SET ' + ', '.join(fields) + ' WHERE id = ? AND user_id = ?', params)
    return get_schedule(conn, schedule_id, user_id) or existing


def delete_schedule(conn, user_id: int, schedule_id: int) -> bool:
    return bool(conn.execute('DELETE FROM schedules WHERE id = ? AND user_id = ?', (schedule_id, user_id)).rowcount)


def run_schedule_now(conn, user_id: int, schedule_id: int) -> int | None:
    """Queue the schedule's job immediately.  Returns the job id (or None if one is already active)."""
    schedule = get_schedule(conn, schedule_id, user_id)
    if not schedule:
        raise services.ServiceError('That schedule does not exist.')
    now = time.time()
    payload = dict(schedule.get('options') or {})
    payload['manual'] = True
    dedupe = 'schedule-run:' + str(schedule_id)
    job_id = enqueue(
        conn, user_id=user_id, identity_id=schedule['identity_id'], kind=schedule['kind'], payload=payload,
        schedule_id=schedule_id, max_attempts=schedule['max_attempts'], backoff=schedule['retry_backoff_seconds'],
        run_after=now, dedupe_key=dedupe,
    )
    if job_id is not None:
        conn.execute('UPDATE schedules SET last_run_at = ?, last_job_id = ?, updated_at = ? WHERE id = ?',
                     (now, job_id, now, schedule_id))
    return job_id


def run_due_schedules(conn, now: float | None = None) -> list[int]:
    """Turn due schedules into jobs.  Returns the ids of jobs created."""
    now = time.time() if now is None else now
    created: list[int] = []
    with _schedule_lock:
        rows = conn.execute(
            "SELECT s.*, i.paused AS identity_paused FROM schedules s JOIN identities i ON i.id = s.identity_id "
            "WHERE s.enabled = 1 AND (s.next_run_at IS NULL OR s.next_run_at <= ?) ORDER BY s.next_run_at, s.id",
            (now,),
        ).fetchall()
        for row in rows:
            schedule = dict(row)
            try:
                next_run = cron.next_after(schedule['cron'], now, schedule.get('timezone') or 'UTC')
            except cron.CronError:
                next_run = None
            if next_run is None:
                conn.execute('UPDATE schedules SET enabled = 0, updated_at = ? WHERE id = ?', (now, schedule['id']))
                continue
            job_id = None
            if not schedule.get('identity_paused'):
                # Never pile up work: if this schedule's previous job is still queued, running or
                # waiting to retry, skip this firing and try again at the next scheduled time.
                busy = conn.execute(
                    "SELECT id FROM jobs WHERE schedule_id = ? AND status IN ('queued', 'running', 'retrying') LIMIT 1",
                    (schedule['id'],),
                ).fetchone()
                if not busy:
                    payload = dict(_loads(schedule.get('options')))
                    # Scheduled jobs never bypass the first-letters warning; manual run-now is marked as manual.
                    payload.pop('manual', None)
                    dedupe = 'schedule:' + str(schedule['id']) + ':' + str(int(schedule.get('next_run_at') or 0))
                    job_id = enqueue(
                        conn, user_id=schedule['user_id'], identity_id=schedule['identity_id'], kind=schedule['kind'],
                        payload=payload, schedule_id=schedule['id'], max_attempts=schedule['max_attempts'],
                        backoff=schedule['retry_backoff_seconds'], run_after=now, dedupe_key=dedupe,
                    )
            conn.execute(
                'UPDATE schedules SET last_run_at = COALESCE(?, last_run_at), last_job_id = COALESCE(?, last_job_id), '
                'next_run_at = ?, updated_at = ? WHERE id = ?',
                (now if job_id is not None else None, job_id, next_run, now, schedule['id']),
            )
            if job_id is not None:
                created.append(job_id)
    return created


# ---------------------------------------------------------------------------------------------
# Background threads
# ---------------------------------------------------------------------------------------------

def _worker_loop(app, stop_event: threading.Event, poll: float) -> None:
    # Engine helpers resolve paths/keys through Flask's ``current_app``; a worker thread
    # must push its own application context for the life of the thread.
    with app.app_context():
        path = app.config['DB_PATH']
        conn = db.connect(path)
        try:
            while not stop_event.is_set():
                job = None
                try:
                    job = claim_next(conn)
                except Exception:
                    log.exception('Could not claim a job')
                if job is None:
                    stop_event.wait(poll)
                    continue
                try:
                    result = execute_job(app, conn, job)
                    complete_job(conn, job['id'], result)
                except Exception as problem:
                    log.exception('Job %s (%s) failed', job.get('id'), job.get('kind'))
                    try:
                        fail_job(conn, job, (str(problem) or type(problem).__name__), app.config.get('JOB_MAX_BACKOFF', 3600))
                    except Exception:
                        log.exception('Could not record job failure')
        finally:
            conn.close()


def _scheduler_loop(app, stop_event: threading.Event, interval: float) -> None:
    with app.app_context():
        conn = db.connect(app.config['DB_PATH'])
        try:
            while not stop_event.is_set():
                try:
                    created = run_due_schedules(conn)
                    if created:
                        log.info('Scheduled jobs queued: %s', created)
                except Exception:
                    log.exception('Scheduler tick failed')
                stop_event.wait(interval)
        finally:
            conn.close()


def start_workers(app) -> None:
    """Start scheduler + worker threads once per app."""
    state = app.extensions.setdefault('openincogni', {})
    if state.get('stop_event') is not None:
        return
    stop_event = threading.Event()
    state['stop_event'] = stop_event
    threads: list[threading.Thread] = []
    threads.append(threading.Thread(
        target=_scheduler_loop, args=(app, stop_event, float(app.config.get('SCHEDULER_INTERVAL', 5))),
        name='openincogni-scheduler', daemon=True,
    ))
    for index in range(max(1, int(app.config.get('WORKER_THREADS', 2)))):
        threads.append(threading.Thread(
            target=_worker_loop, args=(app, stop_event, float(app.config.get('JOB_POLL_INTERVAL', 1))),
            name='openincogni-worker-' + str(index + 1), daemon=True,
        ))
    state['threads'] = threads
    for thread in threads:
        thread.start()


def stop_workers(app, timeout: float = 3.0) -> None:
    state = app.extensions.get('openincogni', {})
    stop_event = state.get('stop_event')
    if stop_event is None:
        return
    stop_event.set()
    for thread in state.get('threads') or []:
        thread.join(timeout=timeout)
    state['stop_event'] = None
    state['threads'] = []
