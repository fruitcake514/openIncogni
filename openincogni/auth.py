"""Accounts, sessions, CSRF protection and login helpers."""

from __future__ import annotations

import functools
import hashlib
import re
import time
from typing import Any

from flask import (
    Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for,
)

from . import audit, cron, db, security
from .security import limiter, new_session_id, new_token, sha256_hex, safe_next_url

auth_bp = Blueprint('auth', __name__)

EMAIL_RE = re.compile(r'^[^@\s]{1,64}@[^@\s]+\.[^@\s]+$')
MAX_FAILED_LOGINS = 6
LOCKOUT_SECONDS = 15 * 60
LOGIN_WINDOW = 15 * 60
PENDING_2FA_SECONDS = 10 * 60


# ---------------------------------------------------------------------------------------------
# Session + request hooks
# ---------------------------------------------------------------------------------------------

def _public_user(row) -> dict[str, Any]:
    return dict(row) if row is not None else None


def current_user():
    return g.get('user')


def hash_session_token(token: str) -> str:
    return sha256_hex('session:' + str(token))


def create_user_session(conn, user_id: int, *, remember: bool = False) -> str:
    token = new_session_id()
    now = time.time()
    lifetime = int(current_app.config.get('REMEMBER_DAYS', 14)) * 86400 if remember else int(current_app.config.get('SESSION_HOURS', 24)) * 3600
    conn.execute(
        'INSERT INTO user_sessions(id, user_id, created_at, last_seen_at, expires_at, ip, user_agent) VALUES(?,?,?,?,?,?,?)',
        (hash_session_token(token), user_id, now, now, now + lifetime,
         audit.client_ip(), (request.headers.get('User-Agent') or '')[:300]),
    )
    return token


def start_login(conn, user_id: int, *, remember: bool = False) -> None:
    """Replace the browser session with a fresh one for this user (prevents session fixation)."""
    old_sid = session.get('sid')
    if old_sid:
        conn.execute('UPDATE user_sessions SET revoked = 1 WHERE id = ?', (hash_session_token(old_sid),))
    session.clear()
    token = create_user_session(conn, user_id, remember=remember)
    session['sid'] = token
    session.permanent = bool(remember)
    session['_csrf'] = new_token(24)
    session.modified = True


def load_logged_in_user() -> None:
    g.user = None
    g.session_row = None
    sid = session.get('sid')
    if not sid or not isinstance(sid, str):
        return
    conn = db.get_db()
    now = time.time()
    row = conn.execute('SELECT * FROM user_sessions WHERE id = ?', (hash_session_token(sid),)).fetchone()
    if not row or row['revoked'] or row['expires_at'] <= now:
        session.pop('sid', None)
        return
    user = conn.execute('SELECT * FROM users WHERE id = ?', (row['user_id'],)).fetchone()
    if not user or not user['is_active']:
        conn.execute('UPDATE user_sessions SET revoked = 1 WHERE id = ?', (row['id'],))
        session.pop('sid', None)
        return
    g.user = dict(user)
    g.session_row = dict(row)
    if now - float(row['last_seen_at'] or 0) > 300:
        conn.execute('UPDATE user_sessions SET last_seen_at = ? WHERE id = ?', (now, row['id']))


@auth_bp.before_app_request
def _before() -> None:
    load_logged_in_user()


# ---------------------------------------------------------------------------------------------
# CSRF
# ---------------------------------------------------------------------------------------------

def csrf_token() -> str:
    token = session.get('_csrf')
    if not token:
        token = new_token(24)
        session['_csrf'] = token
    return token


def _submitted_csrf() -> str:
    if request.form.get('csrf_token'):
        return request.form.get('csrf_token', '')
    return request.headers.get('X-CSRF-Token', '')


@auth_bp.before_app_request
def csrf_protect() -> None:
    if request.method in ('GET', 'HEAD', 'OPTIONS', 'TRACE'):
        return
    sent = _submitted_csrf()
    expected = session.get('_csrf') or ''
    if not sent or not expected or not security.hmac.compare_digest(str(sent), str(expected)):
        abort(400, description='Your session form expired or the security token was missing. Go back, reload the page and try again.')


# ---------------------------------------------------------------------------------------------
# Decorators
# ---------------------------------------------------------------------------------------------

def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if g.get('user') is None:
            if request.method == 'GET':
                next_url = request.full_path.rstrip('?')
                return redirect(url_for('auth.login', next=next_url))
            flash('Please sign in first.', 'warning')
            return redirect(url_for('auth.login'))
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if g.get('user') is None:
            return redirect(url_for('auth.login'))
        if not g.user.get('is_admin'):
            abort(403)
        return view(*args, **kwargs)

    return wrapped


# ---------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------

def clean_email(value: str) -> str:
    return str(value or '').strip().lower()


def valid_email(value: str) -> bool:
    return bool(EMAIL_RE.fullmatch(value or '')) and len(value) <= 254


def _login_limits_exceeded(ip: str, email: str) -> str:
    """Return a reason when a rate limit is hit; the limiter counts every attempt (successful or not)."""
    if not limiter.allow('login:ip:' + ip, 30, LOGIN_WINDOW):
        return 'Too many sign-in attempts from this network. Wait a few minutes and try again.'
    if email and not limiter.allow('login:email:' + email, 12, LOGIN_WINDOW):
        return 'Too many sign-in attempts for this account. Wait a few minutes and try again.'
    return ''


def _check_lockout(user) -> str:
    now = time.time()
    locked_until = float(user['locked_until'] or 0)
    if locked_until > now:
        minutes = max(1, int((locked_until - now + 59) // 60))
        return 'This account is locked after repeated failed sign-ins. Try again in ' + str(minutes) + ' minute(s).'
    return ''


def _record_failed_login(conn, user) -> None:
    failed = int(user['failed_logins'] or 0) + 1
    now = time.time()
    if failed >= MAX_FAILED_LOGINS:
        conn.execute('UPDATE users SET failed_logins = 0, locked_until = ? WHERE id = ?', (now + LOCKOUT_SECONDS, user['id']))
        audit.log_action(conn, user['id'], 'login_locked', 'Locked for 15 minutes after repeated failures')
    else:
        conn.execute('UPDATE users SET failed_logins = ? WHERE id = ?', (failed, user['id']))
    conn.execute('INSERT INTO audit_log(user_id, action, detail, ip, created_at) VALUES(?,?,?,?,?)',
                 (user['id'], 'login_failed', 'Wrong password or verification code', audit.client_ip(), now))


def _recovery_hash(code: str) -> str:
    normalized = str(code or '').strip().upper().replace(' ', '')
    return sha256_hex('recovery:' + str(current_app.config['SECRET_KEY']) + ':' + normalized)


def _consume_recovery_code(conn, user_id: int, code: str) -> bool:
    digest = _recovery_hash(code)
    row = conn.execute('SELECT id FROM recovery_codes WHERE user_id = ? AND code_hash = ? AND used_at IS NULL',
                       (user_id, digest)).fetchone()
    if not row:
        return False
    conn.execute('UPDATE recovery_codes SET used_at = ? WHERE id = ?', (time.time(), row['id']))
    return True


def _audit(conn, action: str, detail: str = '', user_id: int | None = None) -> None:
    uid = user_id if user_id is not None else (g.user['id'] if g.get('user') else None)
    audit.log_action(conn, uid, action, detail)


# ---------------------------------------------------------------------------------------------
# Public pages and authentication
# ---------------------------------------------------------------------------------------------

@auth_bp.route('/')
def landing():
    if g.get('user'):
        return redirect(url_for('views.dashboard'))
    return render_template('landing.html')


@auth_bp.route('/healthz')
def healthz():
    return {'status': 'ok'}


@auth_bp.route('/register', methods=['GET', 'POST'])
def register():
    if g.get('user'):
        return redirect(url_for('views.dashboard'))
    if not current_app.config.get('ALLOW_REGISTRATION', True):
        return render_template('auth/register.html', closed=True), 403
    if request.method == 'POST':
        ip = audit.client_ip()
        if not limiter.allow('register:ip:' + ip, 8, 3600):
            flash('Too many accounts were created from this network recently. Try again later.', 'error')
            return render_template('auth/register.html', closed=False, form=request.form), 429
        email = clean_email(request.form.get('email'))
        display_name = ' '.join(str(request.form.get('display_name') or '').split())[:80]
        timezone = str(request.form.get('timezone') or 'UTC').strip() or 'UTC'
        password = str(request.form.get('password') or '')
        confirm = str(request.form.get('confirm') or '')
        errors = []
        if not valid_email(email):
            errors.append('Enter a valid email address.')
        if not display_name:
            errors.append('Enter a display name.')
        problem = security.password_problem(password)
        if problem:
            errors.append(problem)
        if password != confirm:
            errors.append('The two passwords do not match.')
        try:
            cron.timezone(timezone)
        except cron.CronError:
            errors.append('Choose a valid timezone.')
        if not errors and not request.form.get('agree'):
            errors.append('Please confirm that you understand the tool writes and sends requests on your behalf.')
        conn = db.get_db()
        if not errors:
            existing = conn.execute('SELECT id FROM users WHERE email = ?', (email,)).fetchone()
            if existing:
                errors.append('An account with that email already exists.')
        if errors:
            for error in errors:
                flash(error, 'error')
            return render_template('auth/register.html', closed=False, form=request.form), 400
        now = time.time()
        is_first = conn.execute('SELECT COUNT(*) AS n FROM users').fetchone()['n'] == 0
        with db.immediate(conn):
            cur = conn.execute(
                'INSERT INTO users(email, password_hash, display_name, is_admin, timezone, created_at, password_changed_at) '
                'VALUES(?,?,?,?,?,?,?)',
                (email, security.hash_password(password), display_name, 1 if is_first else 0, timezone, now, now),
            )
            user_id = int(cur.lastrowid)
        audit.log_action(conn, user_id, 'register', 'Account created' + (' (first user, administrator)' if is_first else ''))
        start_login(conn, user_id, remember=False)
        flash('Welcome to OpenIncogni, ' + display_name + '. Create your first identity to begin.', 'success')
        return redirect(url_for('views.dashboard'))
    return render_template('auth/register.html', closed=False, form={})


@auth_bp.route('/login', methods=['GET', 'POST'])
def login():
    if g.get('user'):
        return redirect(url_for('views.dashboard'))
    next_url = safe_next_url(request.values.get('next') or request.args.get('next'))
    if request.method == 'POST':
        email = clean_email(request.form.get('email'))
        password = str(request.form.get('password') or '')
        remember = bool(request.form.get('remember'))
        ip = audit.client_ip()
        limit_message = _login_limits_exceeded(ip, email)
        if limit_message:
            flash(limit_message, 'error')
            return render_template('auth/login.html', next_url=next_url, form=request.form), 429
        conn = db.get_db()
        user = conn.execute('SELECT * FROM users WHERE email = ?', (email,)).fetchone()
        # Verify against a dummy hash for unknown accounts so response timing does not reveal who is registered.
        stored_hash = user['password_hash'] if user else security.hash_password('dummy-password-for-timing')
        password_ok = security.verify_password(stored_hash, password) and bool(user)
        if user:
            lock_message = _check_lockout(user)
            if lock_message:
                flash(lock_message, 'error')
                return render_template('auth/login.html', next_url=next_url, form=request.form), 429
            if not user['is_active']:
                flash('This account has been deactivated. Contact the administrator.', 'error')
                return render_template('auth/login.html', next_url=next_url, form=request.form), 403
        if not password_ok:
            if user:
                _record_failed_login(conn, user)
            else:
                audit.log_action(conn, None, 'login_failed', 'Unknown email: ' + email[:120], ip=ip)
            flash('That email and password do not match an account.', 'error')
            return render_template('auth/login.html', next_url=next_url, form=request.form), 401
        # Successful password step. If 2FA is enabled, ask for the code before creating a session.
        if user['totp_enabled'] and user['totp_secret_enc']:
            session['pending_2fa'] = {'user_id': int(user['id']), 'remember': remember, 'started': time.time(),
                                      'next': next_url}
            return redirect(url_for('auth.two_factor'))
        conn.execute('UPDATE users SET failed_logins = 0, locked_until = 0, last_login_at = ? WHERE id = ?',
                     (time.time(), user['id']))
        start_login(conn, int(user['id']), remember=remember)
        audit.log_action(conn, int(user['id']), 'login', 'Signed in')
        return redirect(next_url)
    return render_template('auth/login.html', next_url=next_url, form={})


@auth_bp.route('/two-factor', methods=['GET', 'POST'])
def two_factor():
    if g.get('user'):
        return redirect(url_for('views.dashboard'))
    pending = session.get('pending_2fa')
    if not isinstance(pending, dict) or time.time() - float(pending.get('started') or 0) > PENDING_2FA_SECONDS:
        session.pop('pending_2fa', None)
        flash('Your sign-in attempt expired. Enter your password again.', 'warning')
        return redirect(url_for('auth.login'))
    conn = db.get_db()
    user = conn.execute('SELECT * FROM users WHERE id = ?', (pending.get('user_id'),)).fetchone()
    if not user or not user['is_active'] or not user['totp_enabled']:
        session.pop('pending_2fa', None)
        return redirect(url_for('auth.login'))
    lock_message = _check_lockout(user)
    if lock_message:
        session.pop('pending_2fa', None)
        flash(lock_message, 'error')
        return redirect(url_for('auth.login'))
    if request.method == 'POST':
        ip = audit.client_ip()
        if not limiter.allow('2fa:ip:' + ip, 25, LOGIN_WINDOW) or not limiter.allow('2fa:user:' + str(user['id']), 12, LOGIN_WINDOW):
            flash('Too many verification attempts. Wait a few minutes and try again.', 'error')
            return render_template('auth/two_factor.html'), 429
        code = re.sub(r'\s+', '', str(request.form.get('code') or ''))
        ok = False
        used_recovery = False
        if re.fullmatch(r'\d{6}', code):
            secret = security.SecretBox(current_app.config['SECRET_KEY']).decrypt(user['totp_secret_enc'])
            ok = bool(secret and security.verify_totp(secret, code))
        if not ok and '-' in code or (not ok and len(code) >= 8 and re.fullmatch(r'[A-Fa-f0-9-]+', code)):
            ok = _consume_recovery_code(conn, int(user['id']), code)
            used_recovery = ok
        if not ok:
            _record_failed_login(conn, user)
            flash('That code was not accepted. Check your authenticator app and try again.', 'error')
            return render_template('auth/two_factor.html'), 401
        remember = bool(pending.get('remember'))
        next_url = safe_next_url(pending.get('next'))
        session.pop('pending_2fa', None)
        conn.execute('UPDATE users SET failed_logins = 0, locked_until = 0, last_login_at = ? WHERE id = ?',
                     (time.time(), user['id']))
        start_login(conn, int(user['id']), remember=remember)
        audit.log_action(conn, int(user['id']), 'login', 'Signed in with two-factor' + (' recovery code' if used_recovery else ''))
        if used_recovery:
            flash('Signed in with a recovery code. That code cannot be used again.', 'info')
        return redirect(next_url)
    return render_template('auth/two_factor.html')


@auth_bp.route('/logout', methods=['POST'])
def logout():
    if g.get('user') and session.get('sid'):
        conn = db.get_db()
        conn.execute('UPDATE user_sessions SET revoked = 1 WHERE id = ?', (hash_session_token(session['sid']),))
        audit.log_action(conn, g.user['id'], 'logout', 'Signed out')
    session.clear()
    flash('You have been signed out.', 'info')
    return redirect(url_for('auth.login'))
