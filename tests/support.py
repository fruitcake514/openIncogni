"""Shared helpers for the OpenIncogni test suite.

Every test gets its own temporary data directory, app instance and database.  Nothing here
touches the network; mail/AI transports are either faked or pointed at closed local ports.
"""

from __future__ import annotations

import html as html_mod
import json
import os
import re
import secrets
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from openincogni import create_app, db, engine_ctx, jobs, mailbox, security, services, stats, triage  # noqa: E402
from openincogni.security import limiter  # noqa: E402

TEST_SECRET = 'unit-test-secret-key-' + 'x' * 32
ALICE_PASSWORD = 'correct-horse-battery-staple'
BOB_PASSWORD = 'another-good-passphrase-123'
ALICE_EMAIL = 'alice@example.com'
BOB_EMAIL = 'bob@example.com'

_FLASH_RE = re.compile(r'<div class="flash flash-(\w+)">.*?<p>(.*?)</p>', re.S)


def flashes(response) -> list[tuple[str, str]]:
    """(category, message) pairs from a rendered page, in order."""
    body = response.get_data(as_text=True)
    return [(cat, html_mod.unescape(msg).strip()) for cat, msg in _FLASH_RE.findall(body)]


def flash_text(response) -> str:
    return ' | '.join(msg for _cat, msg in flashes(response))


class AppTestCase(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        limiter._hits.clear()
        self._tmp = tempfile.TemporaryDirectory(prefix='oi-test-')
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        self.app = create_app({'DATA_DIR': self.tmp, 'TESTING': True, 'SECRET_KEY': TEST_SECRET,
                               'AI_TIMEOUT': 2})
        self.conn = db.connect(self.app.config['DB_PATH'])
        self.addCleanup(self.conn.close)
        self.client = self.new_client()

    # --- clients and HTTP helpers ---------------------------------------------------------

    def new_client(self):
        return self.app.test_client()

    @staticmethod
    def csrf(client) -> str:
        with client.session_transaction() as sess:
            token = sess.get('_csrf')
            if not token:
                token = 'test-csrf-' + secrets.token_urlsafe(12)
                sess['_csrf'] = token
            return token

    def post(self, url: str, data: dict[str, Any] | None = None, *, client=None, follow: bool = False,
             expect: int | None = None, ip: str = '198.51.100.10', csrf: bool = True,
             headers: dict[str, str] | None = None, **kwargs):
        client = client if client is not None else self.client
        payload = dict(data or {})
        if csrf:
            payload.setdefault('csrf_token', self.csrf(client))
        resp = client.post(url, data=payload, follow_redirects=follow,
                           environ_base={'REMOTE_ADDR': ip}, headers=headers, **kwargs)
        wanted = expect if expect is not None else (200 if follow else None)
        if wanted is not None:
            self.assertEqual(resp.status_code, wanted,
                             f'POST {url} -> {resp.status_code} (wanted {wanted}); body: {resp.get_data(as_text=True)[:500]}')
        elif not follow:
            self.assertIn(resp.status_code, (302, 303), f'POST {url} -> {resp.status_code}: {resp.get_data(as_text=True)[:500]}')
        return resp

    def get(self, url: str, *, client=None, expect: int = 200, ip: str = '198.51.100.10',
            headers: dict[str, str] | None = None, **kwargs):
        client = client if client is not None else self.client
        resp = client.get(url, environ_base={'REMOTE_ADDR': ip}, headers=headers, **kwargs)
        if expect is not None:
            self.assertEqual(resp.status_code, expect, f'GET {url} -> {resp.status_code} (wanted {expect}): {resp.get_data(as_text=True)[:500]}')
        return resp

    def register(self, client=None, *, email: str = ALICE_EMAIL, password: str = ALICE_PASSWORD,
                 name: str = 'Alice Example', ip: str = '198.51.100.10', timezone: str = 'UTC',
                 agree: bool = True, follow: bool = False, expect: int | None = None):
        client = client if client is not None else self.client
        data: dict[str, Any] = {'email': email, 'display_name': name, 'timezone': timezone,
                                'password': password, 'confirm': password}
        if agree:
            data['agree'] = '1'
        resp = self.post('/register', data, client=client, ip=ip, follow=follow, expect=expect)
        return resp

    def login(self, client=None, *, email: str = ALICE_EMAIL, password: str = ALICE_PASSWORD,
              remember: bool = False, ip: str = '198.51.100.10', follow: bool = False, expect: int | None = None):
        client = client if client is not None else self.client
        data: dict[str, Any] = {'email': email, 'password': password}
        if remember:
            data['remember'] = '1'
        return self.post('/login', data, client=client, ip=ip, follow=follow, expect=expect)

    def user_id(self, email: str) -> int:
        row = self.conn.execute('SELECT id FROM users WHERE email = ?', (email,)).fetchone()
        self.assertIsNotNone(row, f'no user {email}')
        return int(row['id'])

    def signed_in(self, email: str = ALICE_EMAIL, password: str = ALICE_PASSWORD, ip: str = '198.51.100.10'):
        """Return a fresh test client registered (first time) or logged in as the user."""
        client = self.new_client()
        if self.conn.execute('SELECT 1 FROM users WHERE email = ?', (email,)).fetchone():
            self.login(client, email=email, password=password, ip=ip)
        else:
            self.register(client, email=email, password=password, name=email.split('@')[0].title(), ip=ip)
        return client

    # --- identity helpers -------------------------------------------------------------------

    def identity_form(self, **overrides: Any) -> dict[str, Any]:
        data: dict[str, Any] = {
            'label': 'Alice Personal', 'color': '#0e9f6e', 'timezone': 'UTC', 'name': 'Alice Example',
            'email': ALICE_EMAIL, 'city': 'Austin', 'region': 'Texas', 'country': 'United States',
            'place': 'texas', 'email2': '', 'reply_only': '', 'alias_domain': '', 'own_domain': '', 'language': '',
        }
        data.update(overrides)
        return data

    def create_identity(self, client=None, *, expect: int = 302, **overrides: Any) -> str:
        client = client if client is not None else self.client
        resp = self.post('/identities/new', self.identity_form(**overrides), client=client, expect=expect)
        if expect != 302:
            return ''
        location = resp.headers['Location']
        match = re.search(r'/identities/([a-f0-9]+)$', location)
        self.assertIsNotNone(match, location)
        return match.group(1)

    def make_identity(self, user_id: int = 1, *, email: str = 'jane@example.com', label: str = 'Jane',
                      **overrides: Any) -> str:
        """Create an identity directly through the service layer (inside an app context)."""
        data = self.identity_form(label=label, name='Jane Doe', email=email, **overrides)
        with self.app.app_context():
            return services.create_identity(self.conn, user_id, data)

    def mail_json(self, identity_id: str) -> dict[str, Any] | None:
        path = Path(self.tmp) / 'identities' / identity_id / 'mail.json'
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding='utf-8'))

    def read_state(self, identity_id: str) -> dict[str, Any]:
        path = Path(self.tmp) / 'identities' / identity_id / 'state.json'
        return json.loads(path.read_text(encoding='utf-8'))

    def identity_path(self, identity_id: str) -> Path:
        return Path(self.tmp) / 'identities' / identity_id

    def mailbox_form(self, **overrides: Any) -> dict[str, Any]:
        data: dict[str, Any] = {
            'action': 'save', 'smtp_host': 'smtp.example.com', 'smtp_port': '587', 'smtp_security': 'starttls',
            'smtp_user': '', 'smtp_password': 'app-password-secret', 'imap_host': 'imap.example.com',
            'imap_port': '993', 'imap_security': 'ssl', 'imap_user': '', 'imap_password': '',
        }
        data.update(overrides)
        return data

    def save_valid_mailbox(self, identity_id: str, client=None, email: str = ALICE_EMAIL) -> None:
        resp = self.post(f'/identities/{identity_id}/mailbox',
                         self.mailbox_form(smtp_user=email, imap_user=email), client=client, follow=True)
        self.assertIn('Mailbox saved', flash_text(resp))

    def add_first_letter(self, identity_id: str, client=None) -> str:
        """Prepare a first letter for a broker with an email; return the request reference."""
        state = self.read_state(identity_id)
        chosen = None
        asked = {request.get('broker') for request in state.get('requests', {}).values()}
        for key, broker in state['brokers'].items():
            if (broker.get('email') and not broker.get('left_out') and not key.startswith(('tel-', 'app-'))
                    and key not in asked and key not in state.get('skip', ())):
                chosen = key
                break
        self.assertIsNotNone(chosen, 'no broker with an email in the bundled list')
        resp = self.post(f'/identities/{identity_id}/brokers',
                         {'action': 'prepare', 'key': chosen, 'next': f'/identities/{identity_id}/brokers'},
                         client=client)
        self.assertTrue(resp.headers['Location'].endswith('/send'), resp.headers['Location'])
        after = self.read_state(identity_id)
        drafts = [ref for ref, req in after['requests'].items() if req.get('state') == 'draft']
        self.assertTrue(drafts, 'preparing a letter produced no draft request')
        return drafts[-1]

    def add_form_sheet(self, identity_id: str, client=None) -> str:
        """Prepare a form sheet for a broker without an email; return the request reference."""
        state = self.read_state(identity_id)
        chosen = None
        asked = {request.get('broker') for request in state.get('requests', {}).values()}
        for key, broker in state['brokers'].items():
            if (not broker.get('email') and broker.get('rights_url') and not broker.get('left_out')
                    and not broker.get('business') and not key.startswith(('tel-', 'app-'))
                    and key not in asked):
                chosen = key
                break
        if chosen is None:
            self.skipTest('no form-only broker in the bundled snapshot')
        resp = self.post(f'/identities/{identity_id}/brokers',
                         {'action': 'prepare', 'key': chosen, 'form': '1', 'next': f'/identities/{identity_id}/brokers'},
                         client=client)
        self.assertTrue(resp.headers['Location'].endswith('/forms'), resp.headers['Location'])
        after = self.read_state(identity_id)
        forms = [ref for ref, req in after['requests'].items()
                 if req.get('state') == 'form' or (req.get('state') == 'draft' and req.get('via') == 'form')]
        self.assertTrue(forms, 'preparing a form sheet produced no form request')
        return forms[-1]

    # --- direct helpers ---------------------------------------------------------------------

    def use_conn(self):
        """A DB connection for use inside an app context (the default one is closed by teardown)."""
        return db.connect(self.app.config['DB_PATH'])

    def count(self, sql: str, params: tuple = ()) -> int:
        return int(self.conn.execute(sql, params).fetchone()[0])


def closed_port_url() -> str:
    """A local URL that refuses connections immediately (port 9 discard is closed on test hosts)."""
    return 'http://127.0.0.1:9/v1'
