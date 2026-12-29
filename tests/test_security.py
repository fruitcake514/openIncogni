import unittest

from tests.support import AppTestCase, TEST_SECRET, ALICE_PASSWORD

from openincogni import security
from openincogni.security import SecretBox, SlidingWindowLimiter


class PasswordTests(unittest.TestCase):
    def test_password_rules(self):
        self.assertEqual(security.password_problem('short'), 'Use at least 10 characters.')
        self.assertIn('too common', security.password_problem('password123'))
        self.assertIn('too common', security.password_problem('OpenIncogni'))
        self.assertIn('repetitive', security.password_problem('aaaaaaaaaaaa'))
        self.assertIn('at most', security.password_problem('aB3$' * 60))
        self.assertIsNone(security.password_problem(ALICE_PASSWORD))
        self.assertIsNone(security.password_problem('aB3$aB3$aB3$'))

    def test_hash_and_verify(self):
        hashed = security.hash_password(ALICE_PASSWORD)
        self.assertNotIn(ALICE_PASSWORD, hashed)
        self.assertTrue(hashed.startswith('scrypt:'))
        self.assertTrue(security.verify_password(hashed, ALICE_PASSWORD))
        self.assertFalse(security.verify_password(hashed, ALICE_PASSWORD + 'x'))
        self.assertFalse(security.verify_password('not-a-hash', ALICE_PASSWORD))
        # Two hashes of the same password differ (random salt).
        self.assertNotEqual(hashed, security.hash_password(ALICE_PASSWORD))

    def test_strength_is_bounded(self):
        self.assertEqual(security.password_strength(''), 0)
        weak = security.password_strength('abcdefghij')
        strong = security.password_strength('Correct-Horse-Battery-9!')
        self.assertLess(weak, strong)
        self.assertLessEqual(strong, 100)
        self.assertGreaterEqual(weak, 0)


class SecretBoxTests(unittest.TestCase):
    def setUp(self):
        self.box = SecretBox(TEST_SECRET)
        self.other = SecretBox('a-completely-different-secret-key-000000')

    def test_round_trip(self):
        token = self.box.encrypt('s3cret-app-password')
        self.assertIsInstance(token, str)
        self.assertNotIn('s3cret', token)
        self.assertEqual(self.box.decrypt(token), 's3cret-app-password')
        self.assertNotEqual(token, self.box.encrypt('s3cret-app-password'))  # Fernet includes a random IV

    def test_empty_values(self):
        self.assertIsNone(self.box.encrypt(None))
        self.assertIsNone(self.box.encrypt(''))
        self.assertIsNone(self.box.decrypt(None))
        self.assertIsNone(self.box.decrypt(''))
        self.assertIsNone(self.box.decrypt('garbage'))

    def test_wrong_key_and_tampering(self):
        token = self.box.encrypt('value')
        self.assertIsNone(self.other.decrypt(token))
        tampered = token[:-6] + ('AAAAAA' if not token.endswith('AAAAAA') else 'BBBBBB')
        self.assertIsNone(self.box.decrypt(tampered))

    def test_unicode(self):
        token = self.box.encrypt('pässwörd-🔐-密碼')
        self.assertEqual(self.box.decrypt(token), 'pässwörd-🔐-密碼')


class TotpTests(unittest.TestCase):
    # RFC 6238 seed "12345678901234567890" in base32.
    SECRET = 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ'

    def test_rfc6238_vectors_six_digits(self):
        # RFC vectors are 8 digits; the last six of each are the 6-digit code.
        self.assertEqual(security.totp_at(self.SECRET, 59), '287082')
        self.assertEqual(security.totp_at(self.SECRET, 1111111109), '081804')
        self.assertEqual(security.totp_at(self.SECRET, 1234567890), '005924')

    def test_verify_window(self):
        now = 1_700_000_000.0
        code = security.totp_at(self.SECRET, now)
        self.assertTrue(security.verify_totp(self.SECRET, code, now=now))
        self.assertTrue(security.verify_totp(self.SECRET, code, now=now + 29))   # same step
        self.assertTrue(security.verify_totp(self.SECRET, code, now=now + 30))   # one step ahead
        self.assertTrue(security.verify_totp(self.SECRET, code, now=now - 30))   # one step behind
        self.assertFalse(security.verify_totp(self.SECRET, code, now=now + 90))  # outside window
        stale = security.totp_at(self.SECRET, now + 300)
        self.assertNotEqual(stale, code)
        self.assertFalse(security.verify_totp(self.SECRET, stale, now=now))
        self.assertFalse(security.verify_totp(self.SECRET, 'abcdef', now=now))
        self.assertFalse(security.verify_totp('', code, now=now))
        self.assertFalse(security.verify_totp(self.SECRET, '12345', now=now))

    def test_new_secret_and_uri(self):
        secret = security.generate_totp_secret()
        self.assertGreaterEqual(len(secret), 32)
        self.assertRegex(secret, r'^[A-Z2-7]+$')
        # base32 secrets without padding still decode (our helper pads them).
        code = security.totp_at(secret, 1_700_000_000)
        self.assertRegex(code, r'^\d{6}$')
        self.assertTrue(security.verify_totp(secret, code, now=1_700_000_000))
        uri = security.totp_uri(secret, 'alice@example.com')
        self.assertTrue(uri.startswith('otpauth://totp/'))
        self.assertIn('secret=' + secret, uri)
        self.assertIn('issuer=OpenIncogni', uri)
        self.assertIn('alice%40example.com', uri)

    def test_recovery_codes(self):
        codes = security.generate_recovery_codes()
        self.assertEqual(len(codes), 8)
        self.assertEqual(len(set(codes)), 8)
        for code in codes:
            self.assertRegex(code, r'^[0-9A-F]{4}-[0-9A-F]{4}$')


class LimiterTests(unittest.TestCase):
    def test_sliding_window(self):
        limiter = SlidingWindowLimiter()
        self.assertTrue(all(limiter.allow('k', 3, 60) for _ in range(3)))
        self.assertFalse(limiter.allow('k', 3, 60))
        self.assertTrue(limiter.allow('other', 1, 60))
        self.assertGreaterEqual(limiter.retry_after('k', 60), 1)
        limiter.reset('k')
        self.assertTrue(limiter.allow('k', 3, 60))
        self.assertEqual(limiter.retry_after('missing', 60), 0)

    def test_window_expires(self):
        limiter = SlidingWindowLimiter()
        self.assertTrue(limiter.allow('k', 1, 0.05))
        self.assertFalse(limiter.allow('k', 1, 0.05))
        import time

        time.sleep(0.08)
        self.assertTrue(limiter.allow('k', 1, 0.05))


class UrlSafetyTests(unittest.TestCase):
    def test_safe_next_url(self):
        self.assertEqual(security.safe_next_url('/app'), '/app')
        self.assertEqual(security.safe_next_url('/identities/abc?x=1#frag'), '/identities/abc?x=1#frag')
        for bad in ('https://evil.example/', 'http://evil.example', '//evil.example/x', '/\\evil.example',
                    'javascript:alert(1)', 'app', '', None, ' ///evil'):
            self.assertEqual(security.safe_next_url(bad), '/app', bad)
        self.assertEqual(security.safe_next_url('', '/login'), '/login')
        self.assertEqual(security.safe_next_url('https://evil.example/', '/login'), '/login')

    def test_valid_http_url(self):
        self.assertTrue(security.valid_http_url('https://example.com/path'))
        self.assertTrue(security.valid_http_url('http://localhost:8000'))
        for bad in ('ftp://example.com', 'javascript:alert(1)', 'example.com', 'https://exa mple.com', '', None):
            self.assertFalse(security.valid_http_url(bad))

    def test_tokens(self):
        self.assertNotEqual(security.new_identity_id(), security.new_identity_id())
        self.assertRegex(security.new_identity_id(), r'^[a-f0-9]{16}$')
        token = security.new_session_id()
        self.assertGreaterEqual(len(token), 40)
        self.assertEqual(len(security.sha256_hex(token)), 64)


class SecretKeyFileTests(AppTestCase):
    def test_generated_key_file_is_private_and_reused(self):
        import tempfile
        from pathlib import Path
        from openincogni import create_app

        with tempfile.TemporaryDirectory(prefix='oi-key-') as folder:
            app1 = create_app({'DATA_DIR': folder, 'TESTING': True})
            key_file = Path(folder) / 'secret.key'
            self.assertTrue(key_file.exists())
            self.assertGreaterEqual(len(key_file.read_text().strip()), 32)
            if key_file.stat().st_mode & 0o077:
                self.fail('secret.key is readable by other users: ' + oct(key_file.stat().st_mode))
            app2 = create_app({'DATA_DIR': folder, 'TESTING': True})
            self.assertEqual(app1.config['SECRET_KEY'], app2.config['SECRET_KEY'])
            # The generated key also derives a working SecretBox for encrypted secrets.
            box = app2.extensions['openincogni']['secret_box']
            self.assertEqual(box.decrypt(box.encrypt('round-trip')), 'round-trip')
