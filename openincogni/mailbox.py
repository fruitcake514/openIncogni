"""Per-identity mailbox configuration.

Credentials live encrypted in the app database.  The engine only ever sees the non-secret settings in the
identity's ``mail.json``; passwords are handed to the engine call as arguments and never written to the
engine folder or environment.
"""

from __future__ import annotations

import imaplib
import re
import smtplib
import ssl
import time
from typing import Any

from .vendor.fuck_data_brokers import mailsettings

# A few providers beyond the engine's built-in table.  Values: smtp host, smtp port, smtp security,
# imap host, imap port, imap security.
EXTRA_PROVIDERS: dict[str, tuple[str, int, str, str, int, str]] = {
    'gmail.com': ('smtp.gmail.com', 587, 'starttls', 'imap.gmail.com', 993, 'ssl'),
    'googlemail.com': ('smtp.gmail.com', 587, 'starttls', 'imap.gmail.com', 993, 'ssl'),
    'outlook.com': ('smtp-mail.outlook.com', 587, 'starttls', 'outlook.office365.com', 993, 'ssl'),
    'hotmail.com': ('smtp-mail.outlook.com', 587, 'starttls', 'outlook.office365.com', 993, 'ssl'),
    'live.com': ('smtp-mail.outlook.com', 587, 'starttls', 'outlook.office365.com', 993, 'ssl'),
    'yahoo.com': ('smtp.mail.yahoo.com', 465, 'ssl', 'imap.mail.yahoo.com', 993, 'ssl'),
    'icloud.com': ('smtp.mail.me.com', 587, 'starttls', 'imap.mail.me.com', 993, 'ssl'),
    'me.com': ('smtp.mail.me.com', 587, 'starttls', 'imap.mail.me.com', 993, 'ssl'),
    'fastmail.com': ('smtp.fastmail.com', 465, 'ssl', 'imap.fastmail.com', 993, 'ssl'),
    'fastmail.fm': ('smtp.fastmail.com', 465, 'ssl', 'imap.fastmail.com', 993, 'ssl'),
    'zoho.com': ('smtp.zoho.com', 465, 'ssl', 'imap.zoho.com', 993, 'ssl'),
    'zohomail.com': ('smtp.zoho.com', 465, 'ssl', 'imap.zoho.com', 993, 'ssl'),
    'gmx.com': ('smtp.gmx.com', 465, 'ssl', 'imap.gmx.com', 993, 'ssl'),
    'gmx.net': ('smtp.gmx.net', 465, 'ssl', 'imap.gmx.net', 993, 'ssl'),
    'proton.me': ('127.0.0.1', 1025, 'starttls', '127.0.0.1', 1143, 'starttls'),
    'protonmail.com': ('127.0.0.1', 1025, 'starttls', '127.0.0.1', 1143, 'starttls'),
}

HOST_RE = re.compile(r'^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$')
SECURITY_CHOICES = ('starttls', 'ssl')


def provider_defaults(email: str) -> dict[str, Any]:
    """Sensible server defaults for well-known mailbox providers."""
    domain = str(email or '').strip().lower().rpartition('@')[2]
    if domain in EXTRA_PROVIDERS:
        smtp_host, smtp_port, smtp_security, imap_host, imap_port, imap_security = EXTRA_PROVIDERS[domain]
        return {
            'smtp_host': smtp_host, 'smtp_port': smtp_port, 'smtp_security': smtp_security,
            'imap_host': imap_host, 'imap_port': imap_port, 'imap_security': imap_security,
        }
    smtp = mailsettings.FREE_MAIL.get(domain, '')
    if smtp:
        imap = mailsettings.reading_server(smtp)
        return {
            'smtp_host': smtp, 'smtp_port': 587, 'smtp_security': 'starttls',
            'imap_host': imap, 'imap_port': 993, 'imap_security': 'ssl',
        }
    return {'smtp_host': '', 'smtp_port': 587, 'smtp_security': 'starttls', 'imap_host': '', 'imap_port': 993, 'imap_security': 'ssl'}


def _clean_host(value: Any, label: str) -> str:
    host = str(value or '').strip().lower()
    host = re.sub(r'^[a-z]+://', '', host).split('/')[0]
    if host.startswith('[') and host.endswith(']'):
        host = host[1:-1]
    host = host.split(':')[0] if host.count(':') == 1 else host
    if not host or not HOST_RE.fullmatch(host):
        raise ValueError(f'Enter a valid {label} server name, such as smtp.example.com (without https://).')
    return host


def _clean_port(value: Any, label: str) -> int:
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f'{label} port must be a number between 1 and 65535.')
    if not 1 <= port <= 65535:
        raise ValueError(f'{label} port must be a number between 1 and 65535.')
    return port


def _clean_security(value: Any, label: str) -> str:
    mode = str(value or '').strip().lower()
    if mode not in SECURITY_CHOICES:
        raise ValueError(f'{label} encryption must be STARTTLS or SSL/TLS.')
    return mode


def validate_mailbox(data: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate submitted mailbox fields; returns a clean dict (empty password means "keep existing")."""
    smtp_host = _clean_host(data.get('smtp_host'), 'SMTP')
    imap_host = _clean_host(data.get('imap_host'), 'IMAP')
    smtp_port = _clean_port(data.get('smtp_port'), 'SMTP')
    imap_port = _clean_port(data.get('imap_port'), 'IMAP')
    smtp_security = _clean_security(data.get('smtp_security'), 'SMTP')
    imap_security = _clean_security(data.get('imap_security'), 'IMAP')
    default_user = str(data.get('email') or '').strip()
    smtp_user = str(data.get('smtp_user') or '').strip() or default_user
    imap_user = str(data.get('imap_user') or '').strip() or default_user
    if not smtp_user or not imap_user:
        raise ValueError('Enter the mailbox username for SMTP and IMAP.')
    if len(smtp_user) > 320 or len(imap_user) > 320 or any(ord(c) < 32 for c in smtp_user + imap_user):
        raise ValueError('That mailbox username is not valid.')
    password = str(data.get('smtp_password') or '')
    imap_password = str(data.get('imap_password') or '')
    if len(password) > 1000 or len(imap_password) > 1000:
        raise ValueError('That password is too long.')
    if not password and not existing:
        raise ValueError('Enter the app password for your mailbox.')
    return {
        'email': default_user,
        'smtp_host': smtp_host, 'smtp_port': smtp_port, 'smtp_security': smtp_security, 'smtp_user': smtp_user,
        'imap_host': imap_host, 'imap_port': imap_port, 'imap_security': imap_security, 'imap_user': imap_user,
        'smtp_password': password,
        'imap_password': imap_password,
    }


def get_mailbox(conn, identity_id: str) -> dict[str, Any] | None:
    row = conn.execute('SELECT * FROM mailboxes WHERE identity_id = ?', (identity_id,)).fetchone()
    return dict(row) if row else None


def mailbox_meta(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """The public (non-secret) view passed to the engine or shown in templates."""
    if not row:
        return None
    return {
        'email': row['email'],
        'smtp_host': row['smtp_host'], 'smtp_port': int(row['smtp_port']), 'smtp_security': row['smtp_security'], 'smtp_user': row['smtp_user'],
        'imap_host': row['imap_host'], 'imap_port': int(row['imap_port']), 'imap_security': row['imap_security'], 'imap_user': row['imap_user'],
    }


def save_mailbox(conn, box, identity_id: str, email: str, data: dict[str, Any]) -> dict[str, Any]:
    existing = get_mailbox(conn, identity_id)
    clean = validate_mailbox({**data, 'email': email}, existing)
    old_smtp = box.decrypt(existing['password_enc']) if existing else None
    old_imap = box.decrypt(existing['imap_password_enc']) if existing and existing.get('imap_password_enc') else None
    new_smtp = clean['smtp_password']
    new_imap = clean['imap_password']
    smtp_password = new_smtp or old_smtp or ''
    if not smtp_password:
        raise ValueError('Enter the app password for your mailbox.')
    if new_imap:
        imap_password = new_imap
    elif old_imap is not None:
        imap_password = old_imap
    else:
        # A shared IMAP password follows the SMTP password (including when only SMTP is changed).
        imap_password = new_smtp or old_smtp or smtp_password
    encrypted_smtp = box.encrypt(smtp_password)
    encrypted_imap = box.encrypt(imap_password) if imap_password != smtp_password else None
    conn.execute(
        'INSERT INTO mailboxes(identity_id, email, smtp_host, smtp_port, smtp_security, smtp_user, imap_host, imap_port, imap_security, imap_user, password_enc, imap_password_enc, updated_at) '
        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(identity_id) DO UPDATE SET '
        'email=excluded.email, smtp_host=excluded.smtp_host, smtp_port=excluded.smtp_port, smtp_security=excluded.smtp_security, smtp_user=excluded.smtp_user, '
        'imap_host=excluded.imap_host, imap_port=excluded.imap_port, imap_security=excluded.imap_security, imap_user=excluded.imap_user, '
        'password_enc=excluded.password_enc, imap_password_enc=excluded.imap_password_enc, updated_at=excluded.updated_at',
        (identity_id, email, clean['smtp_host'], clean['smtp_port'], clean['smtp_security'], clean['smtp_user'],
         clean['imap_host'], clean['imap_port'], clean['imap_security'], clean['imap_user'], encrypted_smtp, encrypted_imap, time.time()),
    )
    return get_mailbox(conn, identity_id)


def delete_mailbox(conn, identity_id: str) -> None:
    conn.execute('DELETE FROM mailboxes WHERE identity_id = ?', (identity_id,))


def passwords(row: dict[str, Any] | None, box) -> tuple[str | None, str | None]:
    """Decrypt (smtp_password, imap_password) for a mailbox row."""
    if not row:
        return None, None
    smtp = box.decrypt(row.get('password_enc'))
    imap = box.decrypt(row.get('imap_password_enc')) or smtp
    return smtp, imap


def test_connection(meta: dict[str, Any], smtp_password: str, imap_password: str, timeout: int = 20) -> dict[str, Any]:
    """Try to log in to both servers. Never sends or changes mail. Returns per-protocol results."""
    results = {'smtp': {'ok': False, 'message': ''}, 'imap': {'ok': False, 'message': ''}}
    context = mailsettings.context({'ca': None})
    # SMTP
    try:
        if meta['smtp_security'] == 'ssl':
            server = smtplib.SMTP_SSL(meta['smtp_host'], int(meta['smtp_port']), timeout=timeout, context=context)
        else:
            server = smtplib.SMTP(meta['smtp_host'], int(meta['smtp_port']), timeout=timeout)
        try:
            server.ehlo()
            if meta['smtp_security'] != 'ssl':
                server.starttls(context=context)
                server.ehlo()
            server.login(meta['smtp_user'], smtp_password)
        finally:
            try:
                server.quit()
            except Exception:
                pass
        results['smtp'] = {'ok': True, 'message': 'Signed in to ' + meta['smtp_host'] + '.'}
    except smtplib.SMTPAuthenticationError:
        results['smtp']['message'] = 'The SMTP server rejected that username or password. Most providers need an app password.'
    except ssl.SSLError as problem:
        results['smtp']['message'] = 'TLS problem with the SMTP server: ' + str(problem)[:160]
    except (OSError, smtplib.SMTPException) as problem:
        results['smtp']['message'] = 'Could not sign in to SMTP at ' + meta['smtp_host'] + ':' + str(meta['smtp_port']) + ': ' + (str(problem) or type(problem).__name__)[:200]
    # IMAP
    try:
        if meta['imap_security'] == 'ssl':
            box = imaplib.IMAP4_SSL(meta['imap_host'], int(meta['imap_port']), ssl_context=context)
        else:
            box = imaplib.IMAP4(meta['imap_host'], int(meta['imap_port']))
            try:
                if box.starttls(ssl_context=context)[0] != 'OK':
                    raise imaplib.IMAP4.error('STARTTLS refused')
            except BaseException:
                try:
                    box.shutdown()
                except Exception:
                    pass
                raise
        try:
            box.login(meta['imap_user'], imap_password)
            box.logout()
        except BaseException:
            try:
                box.logout()
            except Exception:
                pass
            raise
        results['imap'] = {'ok': True, 'message': 'Signed in to ' + meta['imap_host'] + '.'}
    except imaplib.IMAP4.error as problem:
        results['imap']['message'] = 'The IMAP server said no: ' + (str(problem) or 'login failed')[:160]
    except ssl.SSLError as problem:
        results['imap']['message'] = 'TLS problem with the IMAP server: ' + str(problem)[:160]
    except (OSError, imaplib.IMAP4.error) as problem:
        results['imap']['message'] = 'Could not sign in to IMAP at ' + meta['imap_host'] + ':' + str(meta['imap_port']) + ': ' + (str(problem) or type(problem).__name__)[:200]
    return results
