"""Account, security, AI settings and administration pages."""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import shutil
import time
from typing import Any

from flask import (
    Blueprint, Response, abort, current_app, flash, g, redirect, render_template, request, session, url_for,
)

from .. import ai, audit, auth, cron, db, engine_ctx, jobs, mailbox, services, triage
from ..security import (
    SecretBox, generate_recovery_codes, generate_totp_secret, hash_password, limiter, new_token,
    password_problem, sha256_hex, totp_uri, verify_password, verify_totp,
)
from .common import flash_problem, truthy

settings_bp = Blueprint('settings', __name__)


def _box():
    return current_app.extensions['openincogni']['secret_box']


# ---------------------------------------------------------------------------------------------
# AI settings
# ---------------------------------------------------------------------------------------------

def _ai_runs(conn, user_id: int, limit: int = 25) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows = conn.execute('SELECT * FROM ai_runs WHERE user_id = ? ORDER BY id DESC LIMIT ?', (user_id, limit)).fetchall()
    totals = conn.execute(
        "SELECT COUNT(*) AS runs, COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
        "COALESCE(SUM(completion_tokens), 0) AS completion_tokens, "
        "COALESCE(SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END), 0) AS errors, "
        "COALESCE(SUM(latency_ms), 0) AS latency_ms FROM ai_runs WHERE user_id = ?", (user_id,)).fetchone()
    totals = dict(totals)
    totals['avg_latency_ms'] = int(totals['latency_ms'] / totals['runs']) if totals['runs'] else 0
    return [dict(row) for row in rows], totals


def _ai_form_config(form, saved: dict[str, Any]) -> dict[str, Any]:
    return {
        'base_url': str(form.get('base_url') or ai.DEFAULT_BASE_URL).strip(),
        'api_key': str(form.get('api_key') or '').strip() or saved.get('api_key') or None,
        'model': str(form.get('model') or saved.get('model') or ai.DEFAULT_MODEL).strip(),
        'temperature': float(form.get('temperature') or 0.2),
        'max_tokens': int(form.get('max_tokens') or 800),
        'enabled': truthy(form.get('enabled')),
        'custom_prompt': str(form.get('custom_prompt') or '')[:2000],
    }


@settings_bp.route('/settings/ai', methods=['GET', 'POST'])
@auth.login_required
def settings_ai():
    conn = db.get_db()
    saved = ai.load_settings(conn, g.user['id'], _box())
    test_result: dict[str, Any] | None = None
    test_error = ''
    if request.method == 'POST':
        action = str(request.form.get('action') or 'save')
        if action == 'save':
            try:
                ai.save_settings(conn, g.user['id'], _box(), dict(request.form), clear_key=truthy(request.form.get('clear_key')))
            except Exception as exc:
                flash('AI settings were not saved: ' + str(exc), 'error')
            else:
                audit.log_action(conn, g.user['id'], 'ai_settings_saved',
                                 'AI ' + ('enabled' if truthy(request.form.get('enabled')) else 'disabled') + ', model ' + str(request.form.get('model') or '')[:80])
                flash('AI settings saved.', 'success')
                return redirect(url_for('settings.settings_ai'))
        elif action == 'test':
            try:
                candidate = _ai_form_config(request.form, saved)
                test_result = ai.test_connection(candidate, timeout=min(25, int(current_app.config.get('AI_TIMEOUT', 45))))
                audit.log_action(conn, g.user['id'], 'ai_test_ok', str(test_result.get('message', ''))[:200])
            except Exception as exc:
                test_error = str(exc)
                audit.log_action(conn, g.user['id'], 'ai_test_failed', test_error[:200])
        else:
            abort(400)
    runs, totals = _ai_runs(conn, g.user['id'])
    pending = triage.pending_suggestion_count(conn, g.user['id'])
    return render_template('settings_ai.html', page='ai', cfg=saved, runs=runs, totals=totals,
                           test_result=test_result, test_error=test_error, pending_suggestions=pending,
                           form=request.form if request.method == 'POST' else None)


# ---------------------------------------------------------------------------------------------
# Account & security
# ---------------------------------------------------------------------------------------------

def _sessions(conn, user_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        'SELECT * FROM user_sessions WHERE user_id = ? AND revoked = 0 AND expires_at > ? ORDER BY last_seen_at DESC',
        (user_id, time.time())).fetchall()
    current = (g.get('session_row') or {}).get('id')
    return [dict(row, is_current=(row['id'] == current)) for row in rows]


@settings_bp.route('/settings/account')
@auth.login_required
def settings_account():
    conn = db.get_db()
    user = conn.execute('SELECT * FROM users WHERE id = ?', (g.user['id'],)).fetchone()
    box = _box()
    pending_secret = None
    if user['totp_pending_enc'] and not user['totp_enabled']:
        pending_secret = box.decrypt(user['totp_pending_enc'])
    recovery_codes = session.pop('recovery_codes_once', None)
    unused_codes = conn.execute('SELECT COUNT(*) AS n FROM recovery_codes WHERE user_id = ? AND used_at IS NULL',
                                (user['id'],)).fetchone()['n']
    activity = audit.recent_activity(conn, user['id'], 15)
    sessions = _sessions(conn, user['id'])
    identity_count = conn.execute('SELECT COUNT(*) AS n FROM identities WHERE user_id = ?', (user['id'],)).fetchone()['n']
    totp_uri_value = totp_uri(pending_secret, user['email']) if pending_secret else ''
    return render_template(
        'settings_account.html', page='account', user=dict(user), pending_secret=pending_secret,
        totp_uri_value=totp_uri_value, recovery_codes=recovery_codes, unused_codes=unused_codes,
        activity=activity, sessions=sessions, identity_count=identity_count,
    )


@settings_bp.route('/settings/profile', methods=['POST'])
@auth.login_required
def settings_profile():
    conn = db.get_db()
    display_name = ' '.join(str(request.form.get('display_name') or '').split())[:80]
    timezone = str(request.form.get('timezone') or 'UTC').strip() or 'UTC'
    if not display_name:
        flash('Display name cannot be empty.', 'error')
        return redirect(url_for('settings.settings_account') + '#profile')
    try:
        cron.timezone(timezone)
    except cron.CronError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('settings.settings_account') + '#profile')
    conn.execute('UPDATE users SET display_name = ?, timezone = ? WHERE id = ?', (display_name, timezone, g.user['id']))
    audit.log_action(conn, g.user['id'], 'account_updated', 'Display name and timezone updated')
    flash('Account details saved.', 'success')
    return redirect(url_for('settings.settings_account') + '#profile')


@settings_bp.route('/settings/password', methods=['POST'])
@auth.login_required
def settings_password():
    conn = db.get_db()
    current = str(request.form.get('current_password') or '')
    new = str(request.form.get('new_password') or '')
    confirm = str(request.form.get('confirm_password') or '')
    if not limiter.allow('password:user:' + str(g.user['id']), 8, 15 * 60):
        flash('Too many password attempts. Wait a few minutes and try again.', 'error')
        return redirect(url_for('settings.settings_account') + '#password')
    if not verify_password(g.user['password_hash'], current):
        flash('Your current password is not correct.', 'error')
        return redirect(url_for('settings.settings_account') + '#password')
    problem = password_problem(new)
    if problem:
        flash(problem, 'error')
        return redirect(url_for('settings.settings_account') + '#password')
    if new != confirm:
        flash('The new passwords do not match.', 'error')
        return redirect(url_for('settings.settings_account') + '#password')
    if new == current:
        flash('Choose a password different from the current one.', 'error')
        return redirect(url_for('settings.settings_account') + '#password')
    now = time.time()
    conn.execute('UPDATE users SET password_hash = ?, password_changed_at = ?, failed_logins = 0, locked_until = 0 WHERE id = ?',
                 (hash_password(new), now, g.user['id']))
    current_sid = (g.get('session_row') or {}).get('id')
    conn.execute('UPDATE user_sessions SET revoked = 1 WHERE user_id = ? AND id != ?', (g.user['id'], current_sid or ''))
    audit.log_action(conn, g.user['id'], 'password_changed', 'Password changed; other sessions signed out')
    flash('Password changed. Every other signed-in session was signed out.', 'success')
    return redirect(url_for('settings.settings_account') + '#password')


@settings_bp.route('/settings/security/totp/start', methods=['POST'])
@auth.login_required
def totp_start():
    conn = db.get_db()
    user = conn.execute('SELECT * FROM users WHERE id = ?', (g.user['id'],)).fetchone()
    if user['totp_enabled']:
        flash('Two-factor authentication is already enabled.', 'info')
        return redirect(url_for('settings.settings_account') + '#twofactor')
    secret = generate_totp_secret()
    conn.execute('UPDATE users SET totp_pending_enc = ? WHERE id = ?', (_box().encrypt(secret), g.user['id']))
    audit.log_action(conn, g.user['id'], 'totp_setup_started', 'Two-factor setup started')
    return redirect(url_for('settings.settings_account') + '#twofactor')


@settings_bp.route('/settings/security/totp/enable', methods=['POST'])
@auth.login_required
def totp_enable():
    conn = db.get_db()
    user = conn.execute('SELECT * FROM users WHERE id = ?', (g.user['id'],)).fetchone()
    if user['totp_enabled']:
        flash('Two-factor authentication is already enabled.', 'info')
        return redirect(url_for('settings.settings_account') + '#twofactor')
    if not limiter.allow('totp-enable:' + str(g.user['id']), 10, 10 * 60):
        flash('Too many attempts. Wait a few minutes and try again.', 'error')
        return redirect(url_for('settings.settings_account') + '#twofactor')
    secret = _box().decrypt(user['totp_pending_enc'])
    code = re.sub(r'\s+', '', str(request.form.get('code') or ''))
    if not secret or not verify_totp(secret, code):
        flash('That six-digit code was not accepted. Check your authenticator and try again.', 'error')
        return redirect(url_for('settings.settings_account') + '#twofactor')
    codes = generate_recovery_codes(8)
    from flask import session

    with db.immediate(conn):
        conn.execute('UPDATE users SET totp_enabled = 1, totp_secret_enc = ?, totp_pending_enc = NULL WHERE id = ?',
                     (_box().encrypt(secret), g.user['id']))
        conn.execute('DELETE FROM recovery_codes WHERE user_id = ?', (g.user['id'],))
        for code_value in codes:
            conn.execute('INSERT INTO recovery_codes(user_id, code_hash) VALUES(?, ?)',
                         (g.user['id'], auth._recovery_hash(code_value)))
        audit.log_action(conn, g.user['id'], 'totp_enabled', 'Two-factor authentication enabled')
    session['recovery_codes_once'] = codes
    flash('Two-factor authentication is on. Save these recovery codes somewhere safe; they are shown only once.', 'success')
    return redirect(url_for('settings.settings_account') + '#twofactor')


@settings_bp.route('/settings/security/totp/disable', methods=['POST'])
@auth.login_required
def totp_disable():
    conn = db.get_db()
    user = conn.execute('SELECT * FROM users WHERE id = ?', (g.user['id'],)).fetchone()
    if not user['totp_enabled']:
        flash('Two-factor authentication is not enabled.', 'info')
        return redirect(url_for('settings.settings_account') + '#twofactor')
    if not limiter.allow('totp-disable:' + str(g.user['id']), 10, 10 * 60):
        flash('Too many attempts. Wait a few minutes and try again.', 'error')
        return redirect(url_for('settings.settings_account') + '#twofactor')
    password = str(request.form.get('password') or '')
    code = re.sub(r'\s+', '', str(request.form.get('code') or ''))
    if not verify_password(user['password_hash'], password):
        flash('Your account password is not correct.', 'error')
        return redirect(url_for('settings.settings_account') + '#twofactor')
    secret = _box().decrypt(user['totp_secret_enc'])
    ok = bool(secret and verify_totp(secret, code))
    if not ok and code:
        ok = auth._consume_recovery_code(conn, user['id'], code)
    if not ok:
        flash('Enter a valid authenticator code or recovery code.', 'error')
        return redirect(url_for('settings.settings_account') + '#twofactor')
    with db.immediate(conn):
        conn.execute('UPDATE users SET totp_enabled = 0, totp_secret_enc = NULL, totp_pending_enc = NULL WHERE id = ?', (g.user['id'],))
        conn.execute('DELETE FROM recovery_codes WHERE user_id = ?', (g.user['id'],))
        audit.log_action(conn, g.user['id'], 'totp_disabled', 'Two-factor authentication disabled')
    flash('Two-factor authentication is off.', 'success')
    return redirect(url_for('settings.settings_account') + '#twofactor')


@settings_bp.route('/settings/security/recovery-codes', methods=['POST'])
@auth.login_required
def recovery_regenerate():
    conn = db.get_db()
    user = conn.execute('SELECT * FROM users WHERE id = ?', (g.user['id'],)).fetchone()
    if not user['totp_enabled']:
        flash('Enable two-factor authentication first.', 'info')
        return redirect(url_for('settings.settings_account') + '#twofactor')
    password = str(request.form.get('password') or '')
    if not verify_password(user['password_hash'], password):
        flash('Your account password is not correct.', 'error')
        return redirect(url_for('settings.settings_account') + '#twofactor')
    codes = generate_recovery_codes(8)
    from flask import session

    with db.immediate(conn):
        conn.execute('DELETE FROM recovery_codes WHERE user_id = ?', (g.user['id'],))
        for code_value in codes:
            conn.execute('INSERT INTO recovery_codes(user_id, code_hash) VALUES(?, ?)',
                         (g.user['id'], auth._recovery_hash(code_value)))
        audit.log_action(conn, g.user['id'], 'recovery_codes_regenerated', 'New recovery codes generated; old ones invalid')
    session['recovery_codes_once'] = codes
    flash('New recovery codes generated. Old codes no longer work.', 'success')
    return redirect(url_for('settings.settings_account') + '#twofactor')


@settings_bp.route('/settings/sessions/<sid>/revoke', methods=['POST'])
@auth.login_required
def session_revoke(sid: str):
    conn = db.get_db()
    current_sid = (g.get('session_row') or {}).get('id')
    if not re.fullmatch(r'[a-f0-9]{64}', sid or ''):
        abort(404)
    row = conn.execute('SELECT * FROM user_sessions WHERE id = ? AND user_id = ?', (sid, g.user['id'])).fetchone()
    if not row:
        abort(404)
    if sid == current_sid:
        flash('Use Sign out to end the session you are using now.', 'info')
        return redirect(url_for('settings.settings_account') + '#sessions')
    conn.execute('UPDATE user_sessions SET revoked = 1 WHERE id = ? AND user_id = ?', (sid, g.user['id']))
    audit.log_action(conn, g.user['id'], 'session_revoked', 'A signed-in session was signed out')
    flash('Session signed out.', 'success')
    return redirect(url_for('settings.settings_account') + '#sessions')


@settings_bp.route('/settings/sessions/revoke-others', methods=['POST'])
@auth.login_required
def sessions_revoke_others():
    conn = db.get_db()
    current_sid = (g.get('session_row') or {}).get('id') or ''
    changed = conn.execute('UPDATE user_sessions SET revoked = 1 WHERE user_id = ? AND id != ? AND revoked = 0',
                           (g.user['id'], current_sid)).rowcount
    audit.log_action(conn, g.user['id'], 'sessions_revoked', str(changed) + ' other session(s) signed out')
    flash(str(changed) + ' other session(s) signed out.', 'success')
    return redirect(url_for('settings.settings_account') + '#sessions')


@settings_bp.route('/settings/activity')
@auth.login_required
def settings_activity():
    conn = db.get_db()
    try:
        page = max(1, int(request.args.get('page') or 1))
    except ValueError:
        page = 1
    size = 50
    total = conn.execute('SELECT COUNT(*) AS n FROM audit_log WHERE user_id = ?', (g.user['id'],)).fetchone()['n']
    pages = max(1, math.ceil(total / size))
    page = min(page, pages)
    rows = conn.execute(
        'SELECT a.*, i.label AS identity_label FROM audit_log a LEFT JOIN identities i ON i.id = a.identity_id '
        'WHERE a.user_id = ? ORDER BY a.id DESC LIMIT ? OFFSET ?', (g.user['id'], size, (page - 1) * size)).fetchall()
    return render_template('activity.html', page='account', activity=[dict(row) for row in rows], total=total,
                           pages=pages, current_page=page)


@settings_bp.route('/settings/export', methods=['POST'])
@auth.login_required
def settings_export():
    conn = db.get_db()
    user = conn.execute('SELECT * FROM users WHERE id = ?', (g.user['id'],)).fetchone()
    identities = services.list_identities(conn, g.user['id'])
    export: dict[str, Any] = {
        'exported_at': dt.datetime.now(dt.timezone.utc).isoformat(),
        'account': {
            'email': user['email'], 'display_name': user['display_name'], 'timezone': user['timezone'],
            'created_at': user['created_at'], 'last_login_at': user['last_login_at'],
            'totp_enabled': bool(user['totp_enabled']), 'is_admin': bool(user['is_admin']),
        },
        'identities': [],
        'schedules': jobs.list_schedules(conn, g.user['id']),
        'jobs': jobs.list_jobs(conn, g.user['id'], limit=500)[0],
        'audit_log': [dict(row) for row in conn.execute('SELECT * FROM audit_log WHERE user_id = ? ORDER BY id', (g.user['id'],)).fetchall()],
        'reply_results': [dict(row) for row in conn.execute('SELECT * FROM reply_results WHERE user_id = ? ORDER BY id', (g.user['id'],)).fetchall()],
        'ai_runs': [dict(row) for row in conn.execute('SELECT * FROM ai_runs WHERE user_id = ? ORDER BY id', (g.user['id'],)).fetchall()],
    }
    ai_cfg = ai.load_settings(conn, g.user['id'], _box())
    export['account']['ai'] = {key: value for key, value in ai_cfg.items() if key not in ('api_key',)}
    for identity in identities:
        box_row = mailbox.get_mailbox(conn, identity['id'])
        state, problem = services.read_state(identity['id'])
        export['identities'].append({
            'identity': identity,
            'mailbox': mailbox.mailbox_meta(box_row) if box_row else None,
            'state': state,
            'state_error': problem or None,
        })
    audit.log_action(conn, g.user['id'], 'data_exported', 'Account data exported')
    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d-%H%M%S')
    return Response(
        json.dumps(export, ensure_ascii=False, indent=2, default=str),
        mimetype='application/json',
        headers={'Content-Disposition': 'attachment; filename=openincogni-export-' + stamp + '.json'},
    )


@settings_bp.route('/settings/delete', methods=['POST'])
@auth.login_required
def settings_delete():
    conn = db.get_db()
    user = conn.execute('SELECT * FROM users WHERE id = ?', (g.user['id'],)).fetchone()
    password = str(request.form.get('password') or '')
    confirm = str(request.form.get('confirm') or '').strip()
    if confirm.upper() != 'DELETE':
        flash('Type DELETE in capitals to confirm closing the account.', 'error')
        return redirect(url_for('settings.settings_account') + '#danger')
    if not verify_password(user['password_hash'], password):
        flash('Your account password is not correct.', 'error')
        return redirect(url_for('settings.settings_account') + '#danger')
    identities = services.list_identities(conn, g.user['id'])
    for identity in identities:
        if engine_ctx.valid_identity_id(identity['id']):
            shutil.rmtree(engine_ctx.identity_dir(identity['id']), ignore_errors=True)
    with db.immediate(conn):
        conn.execute('DELETE FROM audit_log WHERE user_id = ?', (g.user['id'],))
        conn.execute('DELETE FROM ai_runs WHERE user_id = ?', (g.user['id'],))
        conn.execute('DELETE FROM users WHERE id = ?', (g.user['id'],))
    from flask import session

    session.clear()
    flash('Your account and all identities were deleted.', 'success')
    return redirect(url_for('auth.landing'))


# ---------------------------------------------------------------------------------------------
# Administration
# ---------------------------------------------------------------------------------------------

@settings_bp.route('/admin/users')
@auth.admin_required
def admin_users():
    conn = db.get_db()
    rows = conn.execute(
        'SELECT u.*, (SELECT COUNT(*) FROM identities i WHERE i.user_id = u.id) AS identity_count, '
        '(SELECT COUNT(*) FROM user_sessions s WHERE s.user_id = u.id AND s.revoked = 0 AND s.expires_at > ?) AS session_count '
        'FROM users u ORDER BY u.id', (time.time(),)).fetchall()
    active_now = time.time()
    return render_template('admin_users.html', page='admin', users=[dict(row) for row in rows], active_now=active_now)


@settings_bp.route('/admin/users/<int:user_id>/toggle-active', methods=['POST'])
@auth.admin_required
def admin_toggle_active(user_id: int):
    conn = db.get_db()
    if user_id == g.user['id']:
        flash('You cannot deactivate your own account.', 'error')
        return redirect(url_for('settings.admin_users'))
    user = conn.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
    if not user:
        abort(404)
    active = not bool(user['is_active'])
    with db.immediate(conn):
        conn.execute('UPDATE users SET is_active = ? WHERE id = ?', (1 if active else 0, user_id))
        if not active:
            conn.execute('UPDATE user_sessions SET revoked = 1 WHERE user_id = ?', (user_id,))
        audit.log_action(conn, g.user['id'], 'admin_user_active', user['email'] + (' activated' if active else ' deactivated'))
    flash(user['email'] + (' activated.' if active else ' deactivated and signed out.'), 'success')
    return redirect(url_for('settings.admin_users'))


@settings_bp.route('/admin/users/<int:user_id>/toggle-admin', methods=['POST'])
@auth.admin_required
def admin_toggle_admin(user_id: int):
    conn = db.get_db()
    if user_id == g.user['id']:
        flash('You cannot change your own administrator flag.', 'error')
        return redirect(url_for('settings.admin_users'))
    user = conn.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
    if not user:
        abort(404)
    admin = not bool(user['is_admin'])
    conn.execute('UPDATE users SET is_admin = ? WHERE id = ?', (1 if admin else 0, user_id))
    audit.log_action(conn, g.user['id'], 'admin_user_role', user['email'] + (' made administrator' if admin else ' administrator rights removed'))
    flash(user['email'] + (' is now an administrator.' if admin else ' is no longer an administrator.'), 'success')
    return redirect(url_for('settings.admin_users'))
