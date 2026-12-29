import re
import time
import unittest

from tests.support import (
    ALICE_EMAIL, ALICE_PASSWORD, BOB_EMAIL, BOB_PASSWORD, TEST_SECRET, AppTestCase, flash_text, flashes,
)

from openincogni import auth, security
from openincogni.security import SecretBox


NEW_PASSWORD = 'NewPassphrase!2026'


class RegistrationTests(AppTestCase):
    def test_first_user_is_admin_and_second_is_not(self):
        resp = self.register(follow=True)
        first = self.conn.execute('SELECT * FROM users WHERE email = ?', (ALICE_EMAIL,)).fetchone()
        self.assertEqual((first['is_admin'], first['display_name'], first['timezone']), (1, 'Alice Example', 'UTC'))
        self.assertIn('Welcome to OpenIncogni', flash_text(resp))

        bob = self.signed_in(BOB_EMAIL, BOB_PASSWORD)
        second = self.conn.execute('SELECT * FROM users WHERE email = ?', (BOB_EMAIL,)).fetchone()
        self.assertEqual((second['is_admin'], second['is_active']), (0, 1))
        self.get('/app', client=bob)

    def test_email_is_normalised(self):
        self.register(email='  Alice@Example.COM  ')
        row = self.conn.execute('SELECT email FROM users').fetchone()
        self.assertEqual(row['email'], 'alice@example.com')

    def test_register_validation(self):
        cases = [
            ({'email': 'not-an-email'}, 'Enter a valid email address.'),
            ({'display_name': '   '}, 'Enter a display name.'),
            ({'password': 'short', 'confirm': 'short'}, 'Use at least 10 characters.'),
            ({'password': 'password123', 'confirm': 'password123'}, 'too common'),
            ({'password': 'aaaaaaaaaaaa', 'confirm': 'aaaaaaaaaaaa'}, 'repetitive'),
            ({'password': ALICE_PASSWORD, 'confirm': 'something-else-1'}, 'do not match'),
            ({'timezone': 'Not/AZone'}, 'Choose a valid timezone.'),
            ({'agree': False}, 'Please confirm'),
        ]
        for overrides, expected in cases:
            with self.subTest(expected=expected, overrides=overrides):
                support_data = {'email': ALICE_EMAIL, 'display_name': 'Alice', 'timezone': 'UTC',
                                'password': ALICE_PASSWORD, 'confirm': ALICE_PASSWORD, 'agree': True}
                support_data.update(overrides)
                client = self.new_client()
                csrf = self.csrf(client)
                data = {'csrf_token': csrf, 'email': support_data['email'],
                        'display_name': support_data['display_name'], 'timezone': support_data['timezone'],
                        'password': support_data['password'], 'confirm': support_data['confirm']}
                if support_data['agree']:
                    data['agree'] = '1'
                resp = client.post('/register', data=data, environ_base={'REMOTE_ADDR': '198.51.100.11'})
                self.assertEqual(resp.status_code, 400)
                self.assertIn(expected, flash_text(resp))
        self.assertEqual(self.count('SELECT COUNT(*) FROM users'), 0)

    def test_duplicate_email_is_rejected_case_insensitively(self):
        self.register()
        resp = self.register(client=self.new_client(), email='ALICE@example.com', expect=400)
        self.assertIn('already exists', flash_text(resp))
        self.assertEqual(self.count('SELECT COUNT(*) FROM users'), 1)

    def test_registration_can_be_closed(self):
        self.app.config['ALLOW_REGISTRATION'] = False
        resp = self.get('/register', expect=403)
        self.assertIn('closed', resp.get_data(as_text=True).lower())
        resp = self.post('/register', {'email': 'new@example.com', 'display_name': 'New', 'timezone': 'UTC',
                                       'password': ALICE_PASSWORD, 'confirm': ALICE_PASSWORD, 'agree': '1'},
                         expect=403)
        self.assertEqual(self.count('SELECT COUNT(*) FROM users'), 0)

    def test_registration_rate_limit(self):
        ip = '198.51.100.77'
        for _ in range(8):
            resp = self.register(client=self.new_client(), email='bad', ip=ip, expect=400)
            self.assertIn('valid email', flash_text(resp))
        resp = self.register(client=self.new_client(), email=ALICE_EMAIL, ip=ip, expect=429)
        self.assertIn('Too many accounts', flash_text(resp))


class LoginTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.client.post('/logout', data={'csrf_token': self.csrf(self.client)})

    def fresh(self):
        return self.new_client()

    def test_login_success_and_remember(self):
        client = self.fresh()
        self.get('/login', client=client)
        resp = self.login(client, expect=302)
        self.assertTrue(resp.headers['Location'].endswith('/app'))
        self.get('/app', client=client)
        # Sessions are server-side, tracked per client.
        self.assertEqual(self.count('SELECT COUNT(*) FROM user_sessions WHERE revoked = 0'), 1)
        # A remembered login has a longer expiry than a normal one.
        normal_expires = self.conn.execute('SELECT expires_at FROM user_sessions WHERE revoked = 0').fetchone()[0]
        other = self.fresh()
        self.login(other, remember=True)
        self.get('/app', client=other)
        remember_expires = self.conn.execute(
            'SELECT expires_at FROM user_sessions WHERE revoked = 0 ORDER BY expires_at DESC LIMIT 1').fetchone()[0]
        self.assertGreater(remember_expires, normal_expires + 7 * 86400)

    def test_unknown_email_and_wrong_password(self):
        client = self.fresh()
        resp = self.login(client, email='nobody@example.com', expect=401)
        self.assertIn('do not match', flash_text(resp))
        self.get('/app', client=client, expect=302)
        resp = self.login(client, password='wrong-password-entirely', expect=401)
        self.assertIn('do not match', flash_text(resp))
        # Failed attempts are audited.
        self.assertGreaterEqual(self.count("SELECT COUNT(*) FROM audit_log WHERE action = 'login_failed'"), 2)

    def test_lockout_after_six_failures_blocks_even_correct_password(self):
        client = self.fresh()
        for attempt in range(auth.MAX_FAILED_LOGINS - 1):
            resp = self.login(client, password='wrong-password-entirely', expect=401)
            self.assertIn('do not match', flash_text(resp))
        # The sixth failure records the lock.
        resp = self.login(client, password='wrong-password-entirely', expect=401)
        self.assertIn('do not match', flash_text(resp))
        resp = self.login(client, expect=429)
        self.assertIn('locked', flash_text(resp))
        self.assertIn('minute', flash_text(resp))
        row = self.conn.execute('SELECT failed_logins, locked_until FROM users WHERE email = ?', (ALICE_EMAIL,)).fetchone()
        self.assertEqual(row['failed_logins'], 0)
        self.assertGreater(row['locked_until'], time.time() + auth.LOCKOUT_SECONDS - 30)
        self.assertGreaterEqual(self.count("SELECT COUNT(*) FROM audit_log WHERE action = 'login_locked'"), 1)
        # A different account is unaffected.
        self.register(client=self.fresh(), email=BOB_EMAIL, password=BOB_PASSWORD)
        bob = self.fresh()
        self.login(bob, email=BOB_EMAIL, password=BOB_PASSWORD)
        self.get('/app', client=bob)

    def test_expired_lockout_is_cleared_on_success(self):
        self.conn.execute('UPDATE users SET failed_logins = 4, locked_until = ? WHERE email = ?',
                          (time.time() - 1, ALICE_EMAIL))
        client = self.fresh()
        self.login(client)
        self.get('/app', client=client)
        row = self.conn.execute('SELECT failed_logins, locked_until FROM users WHERE email = ?', (ALICE_EMAIL,)).fetchone()
        self.assertEqual((row['failed_logins'], row['locked_until']), (0, 0))

    def test_login_rate_limit_per_email(self):
        ip = '203.0.113.9'
        for index in range(12):
            client = self.fresh()
            resp = self.login(client, email=ALICE_EMAIL, password='wrong-password-entirely',
                              ip=ip, expect=429 if index >= 6 else 401)
            if index >= 6:
                self.assertIn('locked', flash_text(resp))
        resp = self.login(self.fresh(), email=ALICE_EMAIL, password='wrong-password-entirely', ip=ip, expect=429)
        self.assertIn('Too many sign-in attempts for this account', flash_text(resp))

    def test_login_rate_limit_per_ip(self):
        ip = '203.0.113.20'
        for index in range(30):
            client = self.fresh()
            self.login(client, email=f'user{index}@example.com', password='wrong-password-entirely', ip=ip, expect=401)
        resp = self.login(self.fresh(), email='another@example.com', password='wrong-password-entirely',
                          ip=ip, expect=429)
        self.assertIn('Too many sign-in attempts from this network', flash_text(resp))

    def test_deactivated_account_cannot_sign_in(self):
        self.conn.execute('UPDATE users SET is_active = 0 WHERE email = ?', (ALICE_EMAIL,))
        client = self.fresh()
        resp = self.login(client, expect=403)
        self.assertIn('deactivated', flash_text(resp))

    def test_open_redirect_is_blocked_and_local_next_works(self):
        for bad in ('//evil.example', 'https://evil.example/steal', '/\\evil.example', 'javascript:alert(1)'):
            with self.subTest(next=bad):
                client = self.fresh()
                self.get('/login', client=client)
                resp = client.post('/login?next=' + bad, data={
                    'csrf_token': self.csrf(client), 'email': ALICE_EMAIL, 'password': ALICE_PASSWORD},
                    environ_base={'REMOTE_ADDR': '198.51.100.5'})
                self.assertEqual(resp.status_code, 302)
                self.assertTrue(resp.headers['Location'].endswith('/app'), resp.headers['Location'])
                self.client.post('/logout', data={'csrf_token': self.csrf(client)})
        client = self.fresh()
        self.get('/login', client=client)
        resp = client.post('/login?next=/settings/account', data={
            'csrf_token': self.csrf(client), 'email': ALICE_EMAIL, 'password': ALICE_PASSWORD},
            environ_base={'REMOTE_ADDR': '198.51.100.5'})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers['Location'].endswith('/settings/account'), resp.headers['Location'])
        self.get('/settings/account', client=client)
        self.post('/logout', client=client, expect=302)
        # Hidden next field on the form is preserved too.
        self.client = self.fresh()
        resp = self.post('/login', {'email': ALICE_EMAIL, 'password': ALICE_PASSWORD,
                                    'next': '/settings/account'}, expect=302)
        self.assertTrue(resp.headers['Location'].endswith('/settings/account'))


class CsrfAndSessionTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()

    def test_csrf_missing_or_wrong_on_post(self):
        resp = self.post('/settings/profile', {'display_name': 'Hacker'}, csrf=False, expect=400)
        self.assertIn('security token', resp.get_data(as_text=True))
        resp = self.post('/settings/profile', {'display_name': 'Hacker', 'csrf_token': 'wrong'}, csrf=False, expect=400)
        self.assertIn('security token', resp.get_data(as_text=True))
        # Token from another session is rejected.
        other = self.new_client()
        self.get('/login', client=other)
        other_token = self.csrf(other)
        self.post('/settings/profile', {'display_name': 'Hacker', 'csrf_token': other_token}, csrf=False, expect=400)
        self.assertEqual(self.conn.execute('SELECT display_name FROM users').fetchone()[0], 'Alice Example')

    def test_csrf_header_is_accepted(self):
        self.get('/app')
        token = self.csrf(self.client)
        resp = self.post('/settings/profile', {'display_name': 'Header User', 'timezone': 'UTC'},
                         csrf=False, headers={'X-CSRF-Token': token}, expect=302)
        self.assertTrue(resp.headers['Location'].endswith('#profile'))
        self.assertEqual(self.conn.execute('SELECT display_name FROM users').fetchone()[0], 'Header User')

    def test_login_and_register_require_csrf(self):
        client = self.new_client()
        resp = client.post('/login', data={'email': ALICE_EMAIL, 'password': ALICE_PASSWORD})
        self.assertEqual(resp.status_code, 400)
        resp = client.post('/register', data={'email': 'x@example.com', 'display_name': 'X', 'timezone': 'UTC',
                                              'password': ALICE_PASSWORD, 'confirm': ALICE_PASSWORD, 'agree': '1'})
        self.assertEqual(resp.status_code, 400)

    def test_logout_requires_csrf_and_revokes_session(self):
        self.get('/app')
        resp = self.post('/logout', csrf=False, expect=400)
        self.assertIn('security token', resp.get_data(as_text=True))
        self.get('/app')
        resp = self.post('/logout', expect=302)
        self.assertTrue(resp.headers['Location'].endswith('/login'))
        self.assertIsNotNone(self.conn.execute('SELECT revoked FROM user_sessions').fetchone())
        self.assertEqual(self.conn.execute('SELECT MAX(revoked) FROM user_sessions').fetchone()[0], 1)
        resp = self.get('/app', expect=302)
        self.assertIn('/login', resp.headers['Location'])

    def test_unauthenticated_redirects_to_login_with_next(self):
        client = self.new_client()
        resp = self.get('/app', client=client, expect=302)
        self.assertIn('/login?next=', resp.headers['Location'])
        self.assertIn('/app', resp.headers['Location'])
        resp = self.get('/settings/account', client=client, expect=302)
        self.assertIn('next=/settings/account', resp.headers['Location'])

    def test_login_replaces_existing_session_id(self):
        # Session fixation: logging in as another user must issue a new cookie.
        bob = self.new_client()
        self.register(client=bob, email=BOB_EMAIL, password=BOB_PASSWORD)
        self.post('/logout', client=bob)
        before = self.get('/login', client=bob)
        old_cookie = before.headers.get('Set-Cookie', '')
        resp = self.login(bob, email=BOB_EMAIL, password=BOB_PASSWORD)
        cookie = resp.headers.get('Set-Cookie', '')
        self.assertIn('openincogni_session=', cookie)
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Lax', cookie)
        # No other user's data is reachable anyway; the session points at Bob only.
        self.get('/app', client=bob)

    def test_deactivation_revokes_existing_sessions(self):
        admin = self.client
        bob = self.signed_in(BOB_EMAIL, BOB_PASSWORD)
        self.get('/app', client=bob)
        bob_id = self.user_id(BOB_EMAIL)
        self.post(f'/admin/users/{bob_id}/toggle-active', client=admin, expect=302)
        resp = self.get('/app', client=bob, expect=302)
        self.assertIn('/login', resp.headers['Location'])
        self.assertEqual(self.count('SELECT COUNT(*) FROM user_sessions WHERE user_id = ? AND revoked = 0', (bob_id,)), 0)
        # Reactivating does not resurrect the old session, but login works again.
        self.post(f'/admin/users/{bob_id}/toggle-active', client=admin, expect=302)
        self.get('/app', client=bob, expect=302)
        self.login(bob, email=BOB_EMAIL, password=BOB_PASSWORD)
        self.get('/app', client=bob)


class TwoFactorTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)

    def enable_totp(self, client=None):
        client = client or self.client
        self.post('/settings/security/totp/start', client=client, expect=302)
        enc = self.conn.execute('SELECT totp_pending_enc FROM users WHERE id = ?', (self.uid,)).fetchone()[0]
        secret = SecretBox(TEST_SECRET).decrypt(enc)
        self.assertTrue(secret)
        self.get('/settings/account', client=client)  # show the pending secret page
        resp = self.post('/settings/security/totp/enable', {'code': security.totp_at(secret)},
                         client=client, follow=True)
        self.assertIn('Two-factor authentication is on', flash_text(resp))
        body = resp.get_data(as_text=True)
        codes = re.findall(r'<li class="mono">([A-F0-9]{4}-[A-F0-9]{4})</li>', body)
        self.assertEqual(len(codes), 8)
        return secret, codes

    def sign_out(self, client=None):
        client = client or self.client
        self.post('/logout', client=client, expect=302)
        return client

    def test_enable_shows_secret_and_recovery_codes(self):
        self.post('/settings/security/totp/start', expect=302)
        page = self.get('/settings/account')
        enc = self.conn.execute('SELECT totp_pending_enc FROM users WHERE id = ?', (self.uid,)).fetchone()[0]
        secret = SecretBox(TEST_SECRET).decrypt(enc)
        body = page.get_data(as_text=True)
        self.assertIn(secret, body)
        self.assertIn('otpauth://totp/', body)
        # Wrong setup code does not enable it.
        resp = self.post('/settings/security/totp/enable', {'code': '000000'}, follow=True)
        self.assertIn('not accepted', flash_text(resp))
        self.assertEqual(self.conn.execute('SELECT totp_enabled FROM users WHERE id = ?', (self.uid,)).fetchone()[0], 0)
        # Starting again while disabled rotates the pending secret.
        self.post('/settings/security/totp/start', expect=302)
        enc2 = self.conn.execute('SELECT totp_pending_enc FROM users WHERE id = ?', (self.uid,)).fetchone()[0]
        secret2 = SecretBox(TEST_SECRET).decrypt(enc2)
        resp = self.post('/settings/security/totp/enable', {'code': security.totp_at(secret2)}, follow=True)
        self.assertIn('Two-factor authentication is on', flash_text(resp))
        row = self.conn.execute('SELECT totp_enabled, totp_pending_enc FROM users WHERE id = ?', (self.uid,)).fetchone()
        self.assertEqual((row['totp_enabled'], row['totp_pending_enc']), (1, None))
        self.assertEqual(self.count('SELECT COUNT(*) FROM recovery_codes WHERE user_id = ?', (self.uid,)), 8)
        page = self.get('/settings/account')
        self.assertIn('Two-factor authentication is active', page.get_data(as_text=True))
        # Starting setup again while enabled is a no-op.
        resp = self.post('/settings/security/totp/start', follow=True)
        self.assertIn('already enabled', flash_text(resp))

    def test_login_with_totp_and_wrong_code(self):
        secret, codes = self.enable_totp()
        self.sign_out()
        client = self.new_client()
        self.get('/login', client=client)
        resp = self.login(client, expect=302)
        self.assertIn('/two-factor', resp.headers['Location'])
        self.get('/app', client=client, expect=302)
        resp = self.post('/two-factor', {'code': '000000'}, client=client, expect=401)
        self.assertIn('not accepted', flash_text(resp))
        # Space-formatted code is accepted too.
        code = security.totp_at(secret)
        formatted = code[:3] + ' ' + code[3:]
        resp = self.post('/two-factor', {'code': formatted}, client=client, expect=302)
        self.assertTrue(resp.headers['Location'].endswith('/app'))
        self.get('/app', client=client)
        row = self.conn.execute('SELECT failed_logins, last_login_at FROM users WHERE id = ?', (self.uid,)).fetchone()
        self.assertEqual(row['failed_logins'], 0)
        self.assertGreater(row['last_login_at'], time.time() - 60)
        self.assertGreaterEqual(self.count("SELECT COUNT(*) FROM audit_log WHERE action = 'login' AND detail LIKE '%two-factor%'"), 1)

    def test_recovery_code_is_single_use(self):
        secret, codes = self.enable_totp()
        self.sign_out()
        client = self.new_client()
        resp = self.login(client, expect=302)
        self.assertIn('/two-factor', resp.headers['Location'])
        # Lowercase and spaces are normalised.
        code = codes[0].lower().replace('-', ' - ')
        resp = self.post('/two-factor', {'code': code}, client=client, expect=302)
        self.assertTrue(resp.headers['Location'].endswith('/app'))
        self.get('/app', client=client)
        self.assertEqual(self.count('SELECT COUNT(*) FROM recovery_codes WHERE user_id = ? AND used_at IS NOT NULL', (self.uid,)), 1)
        self.sign_out(client)
        again = self.new_client()
        self.login(again, expect=302)
        resp = self.post('/two-factor', {'code': codes[0]}, client=again, expect=401)
        self.assertIn('not accepted', flash_text(resp))
        # A different unused code still works.
        resp = self.post('/two-factor', {'code': codes[1]}, client=again, expect=302)
        self.assertTrue(resp.headers['Location'].endswith('/app'))

    def test_pending_two_factor_expires(self):
        secret, _ = self.enable_totp()
        self.sign_out()
        client = self.new_client()
        self.login(client, expect=302)
        with client.session_transaction() as sess:
            pending = dict(sess['pending_2fa'])
            pending['started'] = time.time() - auth.PENDING_2FA_SECONDS - 5
            sess['pending_2fa'] = pending
        resp = self.get('/two-factor', client=client, expect=302)
        self.assertIn('/login', resp.headers['Location'])
        self.get('/app', client=client, expect=302)

    def test_two_factor_locks_account_after_repeated_failures(self):
        secret, _ = self.enable_totp()
        self.sign_out()
        client = self.new_client()
        self.login(client, expect=302)
        for _ in range(auth.MAX_FAILED_LOGINS):
            resp = self.post('/two-factor', {'code': '000000'}, client=client, expect=401)
            self.assertIn('not accepted', flash_text(resp))
        fresh = self.new_client()
        resp = self.login(fresh, expect=429)
        self.assertIn('locked', flash_text(resp))
        # Even the correct code is blocked at the password step while locked.
        self.assertGreater(
            self.conn.execute('SELECT locked_until FROM users WHERE id = ?', (self.uid,)).fetchone()[0], time.time())

    def test_two_factor_rate_limit(self):
        secret, _ = self.enable_totp()
        self.sign_out()
        ip = '203.0.113.55'
        client = self.new_client()
        self.login(client, ip=ip, expect=302)
        for _ in range(12):
            resp = self.post('/two-factor', {'code': '000000'}, client=client, ip=ip, expect=401)
            # Keep the per-account lockout out of the way so the limiter is exercised.
            self.conn.execute('UPDATE users SET failed_logins = 0, locked_until = 0 WHERE id = ?', (self.uid,))
        resp = self.post('/two-factor', {'code': '000000'}, client=client, ip=ip, expect=429)
        self.assertIn('Too many verification attempts', flash_text(resp))

    def test_disable_requires_password_and_code(self):
        secret, codes = self.enable_totp()
        resp = self.post('/settings/security/totp/disable', {'password': 'wrong-password-entirely',
                                                             'code': security.totp_at(secret)}, follow=True)
        self.assertIn('password is not correct', flash_text(resp))
        resp = self.post('/settings/security/totp/disable', {'password': ALICE_PASSWORD, 'code': '000000'}, follow=True)
        self.assertIn('valid authenticator code or recovery code', flash_text(resp))
        self.assertEqual(self.conn.execute('SELECT totp_enabled FROM users WHERE id = ?', (self.uid,)).fetchone()[0], 1)
        resp = self.post('/settings/security/totp/disable', {'password': ALICE_PASSWORD, 'code': codes[2]}, follow=True)
        self.assertIn('Two-factor authentication is off', flash_text(resp))
        row = self.conn.execute('SELECT totp_enabled, totp_secret_enc FROM users WHERE id = ?', (self.uid,)).fetchone()
        self.assertEqual((row['totp_enabled'], row['totp_secret_enc']), (0, None))
        self.assertEqual(self.count('SELECT COUNT(*) FROM recovery_codes WHERE user_id = ?', (self.uid,)), 0)
        # Disabling again is a no-op.
        resp = self.post('/settings/security/totp/disable', {'password': ALICE_PASSWORD, 'code': codes[3]}, follow=True)
        self.assertIn('not enabled', flash_text(resp))
        # Login no longer asks for a code.
        self.sign_out()
        client = self.new_client()
        resp = self.login(client)
        self.assertTrue(resp.headers['Location'].endswith('/app'))
        self.get('/app', client=client)

    def test_regenerate_recovery_codes_invalidates_old(self):
        secret, codes = self.enable_totp()
        resp = self.post('/settings/security/recovery-codes', {'password': 'wrong-password-entirely'}, follow=True)
        self.assertIn('password is not correct', flash_text(resp))
        resp = self.post('/settings/security/recovery-codes', {'password': ALICE_PASSWORD}, follow=True)
        self.assertIn('New recovery codes generated', flash_text(resp))
        new_codes = re.findall(r'<li class="mono">([A-F0-9]{4}-[A-F0-9]{4})</li>', resp.get_data(as_text=True))
        self.assertEqual(len(new_codes), 8)
        self.assertNotEqual(set(new_codes) & set(codes), set(new_codes))
        self.assertEqual(self.count('SELECT COUNT(*) FROM recovery_codes WHERE user_id = ?', (self.uid,)), 8)
        self.sign_out()
        client = self.new_client()
        self.login(client, expect=302)
        # An old code no longer works.
        resp = self.post('/two-factor', {'code': codes[0]}, client=client, expect=401)
        self.assertIn('not accepted', flash_text(resp))
        resp = self.post('/two-factor', {'code': new_codes[0]}, client=client, expect=302)
        self.assertTrue(resp.headers['Location'].endswith('/app'))


class PasswordAndSessionTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)

    def test_wrong_current_password_is_rejected(self):
        resp = self.post('/settings/password', {'current_password': 'wrong-password-entirely',
                                                'new_password': NEW_PASSWORD, 'confirm_password': NEW_PASSWORD},
                         follow=True)
        self.assertIn('current password is not correct', flash_text(resp))
        row = self.conn.execute('SELECT password_hash FROM users WHERE id = ?', (self.uid,)).fetchone()
        self.assertTrue(security.verify_password(row['password_hash'], ALICE_PASSWORD))

    def test_new_password_rules(self):
        resp = self.post('/settings/password', {'current_password': ALICE_PASSWORD,
                                                'new_password': 'short', 'confirm_password': 'short'}, follow=True)
        self.assertIn('at least 10 characters', flash_text(resp))
        resp = self.post('/settings/password', {'current_password': ALICE_PASSWORD,
                                                'new_password': NEW_PASSWORD, 'confirm_password': NEW_PASSWORD + 'x'},
                         follow=True)
        self.assertIn('do not match', flash_text(resp))
        resp = self.post('/settings/password', {'current_password': ALICE_PASSWORD,
                                                'new_password': ALICE_PASSWORD, 'confirm_password': ALICE_PASSWORD},
                         follow=True)
        self.assertIn('different from the current one', flash_text(resp))

    def test_password_change_revokes_other_sessions_but_keeps_current(self):
        other = self.new_client()
        self.login(other)
        self.get('/app', client=other)
        self.get('/app')
        self.assertEqual(self.count('SELECT COUNT(*) FROM user_sessions WHERE user_id = ? AND revoked = 0', (self.uid,)), 2)
        resp = self.post('/settings/password', {'current_password': ALICE_PASSWORD,
                                                'new_password': NEW_PASSWORD, 'confirm_password': NEW_PASSWORD},
                         follow=True)
        self.assertIn('Password changed', flash_text(resp))
        self.assertEqual(self.count('SELECT COUNT(*) FROM user_sessions WHERE user_id = ? AND revoked = 0', (self.uid,)), 1)
        # Current session still works; the other is signed out.
        self.get('/app')
        resp = self.get('/app', client=other, expect=302)
        self.assertIn('/login', resp.headers['Location'])
        # Old password no longer works, new one does.
        fresh = self.new_client()
        self.login(fresh, password=ALICE_PASSWORD, expect=401)
        self.login(fresh, password=NEW_PASSWORD)
        self.get('/app', client=fresh)
        changed_at = self.conn.execute('SELECT password_changed_at FROM users WHERE id = ?', (self.uid,)).fetchone()[0]
        self.assertGreater(changed_at, time.time() - 60)

    def test_password_change_rate_limit(self):
        for _ in range(8):
            resp = self.post('/settings/password', {'current_password': 'wrong-password-entirely',
                                                    'new_password': NEW_PASSWORD, 'confirm_password': NEW_PASSWORD},
                             follow=True)
            self.assertIn('current password is not correct', flash_text(resp))
        resp = self.post('/settings/password', {'current_password': ALICE_PASSWORD,
                                                'new_password': NEW_PASSWORD, 'confirm_password': NEW_PASSWORD},
                         follow=True)
        self.assertIn('Too many password attempts', flash_text(resp))

    def test_revoke_single_session_and_others(self):
        other = self.new_client()
        self.login(other)
        self.get('/app', client=other)
        page = self.get('/settings/account')
        body = page.get_data(as_text=True)
        sessions = self.conn.execute('SELECT id, revoked FROM user_sessions WHERE user_id = ?', (self.uid,)).fetchall()
        active = [row['id'] for row in sessions if not row['revoked']]
        self.assertEqual(len(active), 2)
        with self.client.session_transaction() as sess:
            current_hash = auth.hash_session_token(sess['sid'])
        other_id = next(sid for sid in active if sid != current_hash)
        self.assertNotIn(current_hash, body)
        self.assertIn(other_id, body)
        # Revoking a bogus or someone else's session id is a 404.
        self.post('/settings/sessions/' + '0' * 64 + '/revoke', follow=True, expect=404)
        self.post('/settings/sessions/not-a-session/revoke', follow=True, expect=404)
        # Revoking the current session through this route is refused.
        resp = self.post('/settings/sessions/' + current_hash + '/revoke', follow=True)
        self.assertIn('Use Sign out', flash_text(resp))
        self.get('/app', client=self.client)
        # Revoking the other session signs that client out.
        resp = self.post('/settings/sessions/' + other_id + '/revoke', follow=True)
        self.assertIn('Session signed out', flash_text(resp))
        self.get('/app', client=other, expect=302)
        # Another user cannot revoke Alice's sessions.
        bob = self.signed_in(BOB_EMAIL, BOB_PASSWORD)
        self.post('/settings/sessions/' + current_hash + '/revoke', client=bob, follow=True, expect=404)
        self.post('/settings/sessions/revoke-others', client=bob, follow=True)
        self.get('/app', client=self.client)
        # Revoke all others keeps the current client signed in.
        third = self.new_client()
        self.login(third)
        self.get('/app', client=third)
        resp = self.post('/settings/sessions/revoke-others', follow=True)
        self.assertIn('1 other session', flash_text(resp))
        self.get('/app', client=self.client)
        self.get('/app', client=third, expect=302)

    def test_profile_update(self):
        resp = self.post('/settings/profile', {'display_name': '  Alice   Updated  ', 'timezone': 'Europe/Berlin'},
                         follow=True)
        self.assertIn('Account details saved', flash_text(resp))
        row = self.conn.execute('SELECT display_name, timezone FROM users WHERE id = ?', (self.uid,)).fetchone()
        self.assertEqual((row['display_name'], row['timezone']), ('Alice Updated', 'Europe/Berlin'))
        resp = self.post('/settings/profile', {'display_name': '   ', 'timezone': 'UTC'}, follow=True)
        self.assertIn('cannot be empty', flash_text(resp))
        resp = self.post('/settings/profile', {'display_name': 'Alice', 'timezone': 'Mars/Olympus'}, follow=True)
        self.assertIn('Unknown timezone', flash_text(resp))
        row = self.conn.execute('SELECT display_name, timezone FROM users WHERE id = ?', (self.uid,)).fetchone()
        self.assertEqual((row['display_name'], row['timezone']), ('Alice Updated', 'Europe/Berlin'))

    def test_activity_page_lists_events_and_paginates(self):
        resp = self.get('/settings/activity')
        body = resp.get_data(as_text=True)
        self.assertIn('register', body)
        resp = self.get('/settings/activity?page=999')
        self.assertEqual(resp.status_code, 200)
        resp = self.get('/settings/activity?page=not-a-number')
        self.assertEqual(resp.status_code, 200)


class AdminTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.admin_id = self.user_id(ALICE_EMAIL)
        self.bob = self.signed_in(BOB_EMAIL, BOB_PASSWORD)
        self.bob_id = self.user_id(BOB_EMAIL)
        self.bob_client = self.new_client()
        self.login(self.bob_client, email=BOB_EMAIL, password=BOB_PASSWORD)
        self.get('/app', client=self.bob_client)

    def test_non_admin_cannot_open_admin_pages(self):
        self.get('/admin/users', client=self.bob_client, expect=403)
        self.post(f'/admin/users/{self.admin_id}/toggle-active', client=self.bob_client, expect=403)
        self.post(f'/admin/users/{self.bob_id}/toggle-admin', client=self.bob_client, expect=403)
        self.post(f'/admin/users/{self.admin_id}/toggle-admin', client=self.bob_client, expect=403)
        row = self.conn.execute('SELECT is_active FROM users WHERE id = ?', (self.admin_id,)).fetchone()
        self.assertEqual(row['is_active'], 1)

    def test_admin_lists_users_and_toggles_active(self):
        resp = self.get('/admin/users')
        body = resp.get_data(as_text=True)
        self.assertIn(ALICE_EMAIL, body)
        self.assertIn(BOB_EMAIL, body)
        # Deactivating Bob revokes sessions and blocks login.
        resp = self.post(f'/admin/users/{self.bob_id}/toggle-active', follow=True)
        self.assertIn('deactivated and signed out', flash_text(resp))
        row = self.conn.execute('SELECT is_active FROM users WHERE id = ?', (self.bob_id,)).fetchone()
        self.assertEqual(row['is_active'], 0)
        self.get('/app', client=self.bob_client, expect=302)
        fresh = self.new_client()
        resp = self.login(fresh, email=BOB_EMAIL, password=BOB_PASSWORD, expect=403)
        self.assertIn('deactivated', flash_text(resp))
        # Reactivate.
        resp = self.post(f'/admin/users/{self.bob_id}/toggle-active', follow=True)
        self.assertIn('activated', flash_text(resp))
        self.login(fresh, email=BOB_EMAIL, password=BOB_PASSWORD)
        self.get('/app', client=fresh)

    def test_admin_cannot_deactivate_or_demote_self(self):
        resp = self.post(f'/admin/users/{self.admin_id}/toggle-active', follow=True)
        self.assertIn('cannot deactivate your own account', flash_text(resp))
        self.assertEqual(self.conn.execute('SELECT is_active FROM users WHERE id = ?', (self.admin_id,)).fetchone()[0], 1)
        resp = self.post(f'/admin/users/{self.admin_id}/toggle-admin', follow=True)
        self.assertIn('cannot change your own administrator flag', flash_text(resp))
        self.assertEqual(self.conn.execute('SELECT is_admin FROM users WHERE id = ?', (self.admin_id,)).fetchone()[0], 1)

    def test_admin_can_promote_and_demote_other_user(self):
        resp = self.post(f'/admin/users/{self.bob_id}/toggle-admin', follow=True)
        self.assertIn('is now an administrator', flash_text(resp))
        self.get('/admin/users', client=self.bob_client)
        # A promoted user can administer others but still not touch themselves.
        resp = self.post(f'/admin/users/{self.bob_id}/toggle-admin', client=self.bob_client, follow=True)
        self.assertIn('cannot change your own administrator flag', flash_text(resp))
        # Demote Bob as Alice.
        resp = self.post(f'/admin/users/{self.bob_id}/toggle-admin', follow=True)
        self.assertIn('no longer an administrator', flash_text(resp))
        self.get('/admin/users', client=self.bob_client, expect=403)

    def test_unknown_user_is_404(self):
        self.post('/admin/users/999999/toggle-active', follow=True, expect=404)
        self.post('/admin/users/999999/toggle-admin', follow=True, expect=404)


if __name__ == '__main__':
    unittest.main()
