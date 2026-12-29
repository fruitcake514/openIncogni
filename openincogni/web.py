"""Flask application factory for OpenIncogni."""

from __future__ import annotations

import datetime as dt
import json
import logging
import secrets as pysecrets
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from flask import Flask, abort, g, jsonify, render_template, request, session
from werkzeug.exceptions import HTTPException

from . import auth, config, db, jobs, security
from .security import SecretBox

BASE_PACKAGE = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_PACKAGE.parent


def _load_or_create_secret(data_dir: Path, provided: str | None, testing: bool) -> str:
    if provided:
        return provided
    path = data_dir / 'secret.key'
    if path.exists():
        try:
            value = path.read_text(encoding='utf-8').strip()
            if len(value) >= 32:
                return value
        except OSError:
            pass
    value = pysecrets.token_urlsafe(48)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding='utf-8')
        try:
            path.chmod(0o600)
        except OSError:
            pass
    except OSError:
        if not testing:
            raise
    return value


def create_app(overrides: dict[str, Any] | None = None) -> Flask:
    overrides = dict(overrides or {})
    app = Flask(
        'openincogni',
        template_folder=str(PROJECT_ROOT / 'templates'),
        static_folder=str(PROJECT_ROOT / 'static'),
        static_url_path='/static',
    )
    cfg = config.build_config(overrides)
    cfg['SECRET_KEY'] = _load_or_create_secret(Path(cfg['DATA_DIR']), cfg.get('SECRET_KEY'), bool(cfg.get('TESTING')))
    app.config.update(cfg)
    # Flask's own session cookie hardening.
    app.config.update(
        SESSION_COOKIE_NAME=cfg.get('SESSION_COOKIE_NAME', 'openincogni_session'),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
        SESSION_COOKIE_SECURE=bool(cfg.get('SECURE_COOKIES')),
        PERMANENT_SESSION_LIFETIME=dt.timedelta(days=int(cfg.get('REMEMBER_DAYS', 14))),
        MAX_CONTENT_LENGTH=int(cfg.get('MAX_CONTENT_LENGTH', 4 * 1024 * 1024)),
        JSON_SORT_KEYS=False,
    )
    app.json.sort_keys = False

    logging.basicConfig(level=logging.INFO if not cfg.get('DEBUG') else logging.DEBUG,
                        format='%(asctime)s %(levelname)s %(name)s: %(message)s')

    # Directories and database.
    data_dir = Path(app.config['DATA_DIR'])
    Path(app.config['IDENTITIES_DIR']).mkdir(parents=True, exist_ok=True)
    try:
        Path(app.config['IDENTITIES_DIR']).chmod(0o700)
    except OSError:
        pass
    db.init_db(app.config['DB_PATH'])

    box = SecretBox(app.config['SECRET_KEY'])
    app.extensions['openincogni'] = {
        'secret_box': box,
        'stop_event': None,
        'threads': [],
    }
    # Recover jobs interrupted by a previous crash / restart.
    conn = db.connect(app.config['DB_PATH'])
    try:
        jobs.recover_stuck_jobs(conn)
    finally:
        conn.close()

    app.teardown_appcontext(db.close_db)

    # Blueprints.
    from .views import automation_bp, main_bp, settings_bp

    app.register_blueprint(auth.auth_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(automation_bp)
    app.register_blueprint(settings_bp)

    _register_template_helpers(app)
    _register_error_handlers(app)
    _register_security_headers(app)

    if app.config.get('START_BACKGROUND'):
        jobs.start_workers(app)
    return app


# ---------------------------------------------------------------------------------------------
# Template helpers
# ---------------------------------------------------------------------------------------------

def _user_tz() -> ZoneInfo:
    name = None
    user = g.get('user')
    if user:
        name = user.get('timezone')
    try:
        return ZoneInfo(name or 'UTC')
    except Exception:
        return ZoneInfo('UTC')


def _fmt_dt(value: Any, style: str = 'short') -> str:
    if not value:
        return '—'
    try:
        ts = float(value)
        moment = dt.datetime.fromtimestamp(ts, _user_tz())
    except (TypeError, ValueError, OverflowError, OSError):
        return '—'
    if style == 'date':
        return moment.strftime('%b %d, %Y')
    if style == 'day':
        return moment.strftime('%Y-%m-%d')
    if style == 'time':
        return moment.strftime('%H:%M')
    if style == 'datetime':
        return moment.strftime('%b %d, %Y · %H:%M %Z')
    if style == 'input':
        return moment.strftime('%Y-%m-%dT%H:%M')
    return moment.strftime('%b %d, %H:%M')


def _ago(value: Any) -> str:
    if not value:
        return '—'
    try:
        seconds = time.time() - float(value)
    except (TypeError, ValueError):
        return '—'
    if seconds < 0:
        return _until(value)
    if seconds < 45:
        return 'just now'
    if seconds < 3600:
        return str(int(seconds // 60)) + ' min ago'
    if seconds < 86400:
        return str(int(seconds // 3600)) + ' h ago'
    return str(int(seconds // 86400)) + ' d ago'


def _until(value: Any) -> str:
    if not value:
        return '—'
    try:
        seconds = float(value) - time.time()
    except (TypeError, ValueError):
        return '—'
    if seconds <= 0:
        return 'due now'
    if seconds < 60:
        return 'in ' + str(max(1, int(seconds))) + 's'
    if seconds < 3600:
        return 'in ' + str(int(seconds // 60)) + ' min'
    if seconds < 86400:
        return 'in ' + str(int(seconds // 3600)) + ' h'
    return 'in ' + str(int(seconds // 86400)) + ' d'


def _fmt_duration(value: Any) -> str:
    try:
        seconds = max(0, int(float(value)))
    except (TypeError, ValueError):
        return '—'
    if seconds < 60:
        return str(seconds) + 's'
    if seconds < 3600:
        return str(seconds // 60) + 'm ' + str(seconds % 60) + 's'
    if seconds < 86400:
        return str(seconds // 3600) + 'h ' + str((seconds % 3600) // 60) + 'm'
    return str(seconds // 86400) + 'd ' + str((seconds % 86400) // 3600) + 'h'


def _shorten(value: Any, length: int = 90) -> str:
    text = ' '.join(str(value or '').split())
    if len(text) <= length:
        return text
    return text[: max(1, length - 1)].rstrip() + '…'


def _pretty_json(value: Any) -> str:
    try:
        return json.dumps(value, indent=2, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _initials(value: Any) -> str:
    parts = [part for part in str(value or '').split() if part]
    if not parts:
        return '?'
    return (parts[0][0] + (parts[-1][0] if len(parts) > 1 else '')).upper()


def _register_template_helpers(app: Flask) -> None:
    app.jinja_env.filters['dt'] = _fmt_dt
    app.jinja_env.filters['ago'] = _ago
    app.jinja_env.filters['until'] = _until
    app.jinja_env.filters['duration'] = _fmt_duration
    app.jinja_env.filters['shorten'] = _shorten
    app.jinja_env.filters['pretty_json'] = _pretty_json
    app.jinja_env.filters['initials'] = _initials

    @app.context_processor
    def inject_globals() -> dict[str, Any]:
        user = g.get('user')
        pending_jobs = 0
        pending_suggestions = 0
        nav_identities: list[dict[str, Any]] = []
        if user:
            conn = db.get_db()
            pending_jobs = conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE user_id = ? AND status IN ('queued', 'running', 'retrying')",
                (user['id'],)).fetchone()['n']
            pending_suggestions = conn.execute(
                "SELECT COUNT(*) AS n FROM ai_suggestions WHERE user_id = ? AND status = 'pending'",
                (user['id'],)).fetchone()['n']
            nav_identities = [dict(row) for row in conn.execute(
                'SELECT id, label, color, paused FROM identities WHERE user_id = ? ORDER BY created_at, id',
                (user['id'],)).fetchall()]
        return {
            'current_user': user,
            'subpage': _SUBPAGES.get(request.endpoint, ''),
            'csrf_token': auth.csrf_token,
            'nav_pending_jobs': pending_jobs,
            'nav_pending_suggestions': pending_suggestions,
            'nav_identities': nav_identities,
            'app_name': 'OpenIncogni',
            'now_year': dt.datetime.now().year,
            'job_kinds': jobs.JOB_KINDS,
            'cron_presets': jobs.CRON_PRESETS,
            'timezones': _timezones(),
        }

    @app.context_processor
    def inject_helpers() -> dict[str, Any]:
        return {'identity_url': _identity_url}


_SUBPAGES = {
    'views.identity_overview': 'overview',
    'views.identity_profile': 'profile',
    'views.identity_brokers': 'brokers',
    'views.identity_requests': 'requests',
    'views.request_detail': 'requests',
    'views.identity_send': 'send',
    'views.identity_forms': 'forms',
    'views.identity_replies': 'replies',
    'views.identity_mailbox': 'mailbox',
}


def _identity_url(identity_id: str, endpoint: str, **values: Any) -> str:
    from flask import url_for

    return url_for(endpoint, identity_id=identity_id, **values)


_TIMEZONES_CACHE: list[str] | None = None


def _timezones() -> list[str]:
    global _TIMEZONES_CACHE
    if _TIMEZONES_CACHE is None:
        from . import cron

        _TIMEZONES_CACHE = cron.timezone_names()
    return _TIMEZONES_CACHE


# ---------------------------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------------------------

def _wants_json() -> bool:
    if request.path.startswith('/healthz'):
        return True
    accept = request.headers.get('Accept', '')
    return request.is_json or ('application/json' in accept and 'text/html' not in accept)


def _register_error_handlers(app: Flask) -> None:
    @app.errorhandler(400)
    def bad_request(error):
        message = getattr(error, 'description', None) or 'The request could not be understood.'
        if _wants_json():
            return jsonify({'error': message}), 400
        return render_template('errors/error.html', code=400, title='Bad request', message=message), 400

    @app.errorhandler(401)
    def unauthorized(error):
        if _wants_json():
            return jsonify({'error': 'Please sign in.'}), 401
        return render_template('errors/error.html', code=401, title='Sign in required', message='Please sign in to continue.'), 401

    @app.errorhandler(403)
    def forbidden(error):
        message = 'You do not have permission to view this page.'
        if _wants_json():
            return jsonify({'error': message}), 403
        return render_template('errors/error.html', code=403, title='Not allowed', message=message), 403

    @app.errorhandler(404)
    def not_found(error):
        message = 'That page or record does not exist.'
        if _wants_json():
            return jsonify({'error': message}), 404
        return render_template('errors/error.html', code=404, title='Not found', message=message), 404

    @app.errorhandler(405)
    def method_not_allowed(error):
        if _wants_json():
            return jsonify({'error': 'Method not allowed.'}), 405
        return render_template('errors/error.html', code=405, title='Not allowed', message='That action is not available here.'), 405

    @app.errorhandler(413)
    def too_large(error):
        if _wants_json():
            return jsonify({'error': 'That upload is too large.'}), 413
        return render_template('errors/error.html', code=413, title='Too large', message='That submission is too large.'), 413

    @app.errorhandler(429)
    def too_many(error):
        message = getattr(error, 'description', None) or 'Too many requests. Slow down and try again shortly.'
        if _wants_json():
            return jsonify({'error': message}), 429
        return render_template('errors/error.html', code=429, title='Slow down', message=message), 429

    @app.errorhandler(500)
    def server_error(error):
        app.logger.exception('Unhandled error on %s', request.path)
        message = 'Something went wrong on our side. The action was not completed. Try again.'
        if _wants_json():
            return jsonify({'error': message}), 500
        return render_template('errors/error.html', code=500, title='Server error', message=message), 500

    @app.errorhandler(Exception)
    def unhandled(error):
        if isinstance(error, HTTPException):
            return error
        app.logger.exception('Unhandled error on %s', request.path)
        message = 'Something went wrong on our side. The action was not completed. Try again.'
        if _wants_json():
            return jsonify({'error': message}), 500
        return render_template('errors/error.html', code=500, title='Server error', message=message), 500


# ---------------------------------------------------------------------------------------------
# Security headers
# ---------------------------------------------------------------------------------------------

CSP = (
    "default-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; "
    "object-src 'none'; img-src 'self' data:; font-src 'self'; style-src 'self'; script-src 'self'; "
    "connect-src 'self'"
)


def _register_security_headers(app: Flask) -> None:
    @app.after_request
    def headers(response):
        response.headers.setdefault('Content-Security-Policy', CSP)
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'DENY')
        response.headers.setdefault('Referrer-Policy', 'same-origin')
        response.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=(), payment=(), usb=()')
        response.headers.setdefault('Cross-Origin-Opener-Policy', 'same-origin')
        if request.is_secure or app.config.get('FORCE_HSTS'):
            response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')
        if not request.path.startswith('/static/'):
            response.headers.setdefault('Cache-Control', 'no-store')
            response.headers.setdefault('Pragma', 'no-cache')
        return response
