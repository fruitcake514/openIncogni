"""Configuration for the OpenIncogni web app.

Everything is driven by environment variables with sensible local-first defaults.
"""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path | None = None) -> None:
    """Load KEY=VALUE lines from a .env file without overriding the real environment.

    Optional convenience so ``python run.py`` picks up ``.env``; production setups can
    keep using their process manager's environment or systemd ``EnvironmentFile``.
    """
    env_path = Path(path) if path else BASE_DIR / '.env'
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding='utf-8').splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        if line.startswith('export '):
            line = line[7:].lstrip()
        key, _, value = line.partition('=')
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


def build_config(overrides: dict | None = None) -> dict:
    overrides = dict(overrides or {})
    if not overrides.get('TESTING'):
        load_dotenv()
    data_dir = Path(
        overrides.get('DATA_DIR')
        or os.environ.get('OPENINCOGNI_DATA_DIR')
        or (BASE_DIR / 'data')
    ).expanduser()
    try:
        data_dir = data_dir.resolve()
    except OSError:
        pass
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(data_dir, 0o700)
    except OSError:
        pass

    config = {
        'BASE_DIR': BASE_DIR,
        'DATA_DIR': data_dir,
        'DB_PATH': data_dir / 'openincogni.db',
        'IDENTITIES_DIR': data_dir / 'identities',
        'SECRET_KEY': overrides.get('SECRET_KEY') or os.environ.get('OPENINCOGNI_SECRET_KEY'),
        'TESTING': bool(overrides.get('TESTING', False)),
        'DEBUG': bool(overrides.get('DEBUG', _env_bool('OPENINCOGNI_DEBUG'))),
        'ALLOW_REGISTRATION': _env_bool('OPENINCOGNI_ALLOW_REGISTRATION', True),
        'SECURE_COOKIES': _env_bool('OPENINCOGNI_SECURE_COOKIES', False),
        'SESSION_COOKIE_NAME': 'openincogni_session',
        'SESSION_COOKIE_HTTPONLY': True,
        'SESSION_COOKIE_SAMESITE': 'Lax',
        'SESSION_COOKIE_SECURE': _env_bool('OPENINCOGNI_SECURE_COOKIES', False),
        'PERMANENT_SESSION_LIFETIME': 14 * 24 * 3600,
        'SESSION_HOURS': int(os.environ.get('OPENINCOGNI_SESSION_HOURS', '24')),
        'REMEMBER_DAYS': 14,
        'MAX_CONTENT_LENGTH': 4 * 1024 * 1024,
        'START_BACKGROUND': not bool(overrides.get('TESTING', False))
            and not _env_bool('OPENINCOGNI_DISABLE_WORKERS', False),
        'WORKER_THREADS': int(os.environ.get('OPENINCOGNI_WORKERS', '2')),
        'SCHEDULER_INTERVAL': float(os.environ.get('OPENINCOGNI_SCHEDULER_INTERVAL', '5')),
        'JOB_POLL_INTERVAL': float(os.environ.get('OPENINCOGNI_JOB_POLL_INTERVAL', '1')),
        'JOB_MAX_BACKOFF': int(os.environ.get('OPENINCOGNI_JOB_MAX_BACKOFF', '3600')),
        'AI_TIMEOUT': int(os.environ.get('OPENINCOGNI_AI_TIMEOUT', '45')),
        'HOST': os.environ.get('OPENINCOGNI_HOST', '127.0.0.1'),
        'PORT': int(os.environ.get('OPENINCOGNI_PORT', '5000')),
        'TRUST_PROXY': _env_bool('OPENINCOGNI_TRUST_PROXY', False),
    }
    config.update(overrides)
    return config
