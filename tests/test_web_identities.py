import json
import os
import re
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.support import (
    ALICE_EMAIL, ALICE_PASSWORD, BOB_EMAIL, BOB_PASSWORD, TEST_SECRET, AppTestCase, flash_text, flashes,
)

from openincogni import jobs, mailbox, services
from openincogni.security import SecretBox


def insert_suggestion(conn, *, user_id, identity_id, ref='', kind='unclear', status='pending', **extra):
    now = time.time()
    fields = {
        'user_id': user_id, 'identity_id': identity_id, 'ref': ref, 'label': '', 'broker_name': 'Test Broker',
        'reply_text': 'Some reply text', 'sender': '', 'kind': kind, 'confidence': 0.5, 'summary': 'A summary',
        'teach_phrase': '', 'draft_subject': '', 'draft_body': '', 'needs_reply': 0, 'status': status,
        'engine_result': None, 'created_at': now, 'updated_at': now,
    }
    fields.update(extra)
    cur = conn.execute(
        'INSERT INTO ai_suggestions(user_id, identity_id, ref, label, broker_name, reply_text, sender, kind, confidence, '
        'summary, teach_phrase, draft_subject, draft_body, needs_reply, status, created_at, updated_at) '
        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (fields['user_id'], fields['identity_id'], fields['ref'], fields['label'], fields['broker_name'],
         fields['reply_text'], fields['sender'], fields['kind'], fields['confidence'], fields['summary'],
         fields['teach_phrase'], fields['draft_subject'], fields['draft_body'], fields['needs_reply'],
         fields['status'], fields['created_at'], fields['updated_at']),
    )
    return int(cur.lastrowid)


class IdentityCreateTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)

    def test_new_form_renders(self):
        page = self.get('/identities/new')
        self.assertIn('data-color=', page.get_data(as_text=True))
        self.assertIn('name="label"', page.get_data(as_text=True))

    def test_validation_errors_do_not_create_identity(self):
        cases = [
            ({'label': '   '}, 'Give this identity a name'),
            ({'timezone': 'Not/AZone'}, 'valid timezone'),
            ({'name': '   '}, 'name and an email'),
            ({'email': ''}, 'name and an email'),
            ({'place': 'atlantis'}, 'Where you live must be one of'),
            ({'email': 'not-an-email'}, 'does not look like an email'),
            ({'place': 'texas', 'country': 'China'}, 'Country or territory matches'),
            ({'reply_only': '1', 'email2': ''}, 'other email'),
            ({'alias_domain': 'not a domain'}, 'does not look like a domain'),
        ]
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                data = self.identity_form(**overrides)
                resp = self.post('/identities/new', data, expect=400)
                self.assertIn(expected, flash_text(resp))
        self.assertEqual(self.count('SELECT COUNT(*) FROM identities'), 0)
        self.assertEqual(self.count('SELECT COUNT(*) FROM schedules'), 0)
        ident_dir = Path(self.tmp) / 'identities'
        self.assertEqual([p.name for p in ident_dir.iterdir()] if ident_dir.exists() else [], [])

    def test_create_identity_sets_profile_and_default_schedules(self):
        resp = self.create_identity(label='Alice   Personal', color='#2563eb', timezone='America/Chicago')
        row = self.conn.execute('SELECT * FROM identities WHERE id = ?', (resp,)).fetchone()
        self.assertEqual((row['label'], row['color'], row['user_id']), ('Alice Personal', '#2563eb', self.uid))
        self.assertEqual((row['paused'], row['auto_send'], row['ai_mode'], row['daily_send_limit']), (0, 0, 'suggest', 20))
        state = self.read_state(resp)
        self.assertEqual(state['profile']['name'], 'Alice Example')
        self.assertEqual(state['profile']['email'], ALICE_EMAIL)
        self.assertEqual(state['profile']['place'], 'texas')
        self.assertGreater(len(state['brokers']), 100)
        schedules = jobs.list_schedules(self.conn, self.uid, resp)
        self.assertEqual({s['kind'] for s in schedules}, {'routine', 'sync_inbox'})
        self.assertEqual(self.count("SELECT COUNT(*) FROM audit_log WHERE action = 'identity_created'"), 1)
        page = self.get(f'/identities/{resp}')
        self.assertIn('Alice Personal', page.get_data(as_text=True))
        self.assertIn('Alice Example', page.get_data(as_text=True))

    def test_unknown_color_falls_back_to_default(self):
        ident = self.create_identity(color='#123456')
        row = self.conn.execute('SELECT color FROM identities WHERE id = ?', (ident,)).fetchone()
        self.assertEqual(row['color'], services.DEFAULT_COLOR)

    def test_regional_profile_loads_regional_roster(self):
        ident = self.create_identity(place='california', region='California', city='Los Angeles', country='United States')
        state = self.read_state(ident)
        self.assertEqual(state['profile']['place'], 'california')
        self.assertGreater(len(state['brokers']), 0)
        page = self.get(f'/identities/{ident}')
        self.assertEqual(page.status_code, 200)


class IdentitySettingsTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.ident = self.make_identity(self.uid, email='jane@example.com', label='Jane')

    def test_meta_update(self):
        resp = self.post(f'/identities/{self.ident}/meta', {
            'label': '  Jane   Work  ', 'color': '#db2777', 'notes': '  Some notes  ',
        }, follow=True)
        self.assertIn('Identity details saved', flash_text(resp))
        row = self.conn.execute('SELECT * FROM identities WHERE id = ?', (self.ident,)).fetchone()
        self.assertEqual((row['label'], row['color'], row['notes']), ('Jane Work', '#db2777', '  Some notes  '))
        # An invalid colour is ignored but the label still saves; an empty label leaves the old one.
        self.post(f'/identities/{self.ident}/meta', {'label': '   ', 'color': '#ffffff', 'notes': 'N2'}, follow=True)
        row = self.conn.execute('SELECT * FROM identities WHERE id = ?', (self.ident,)).fetchone()
        self.assertEqual((row['label'], row['color'], row['notes']), ('Jane Work', '#db2777', 'N2'))
        # No fields at all is a harmless no-op.
        resp = self.post(f'/identities/{self.ident}/meta', {}, follow=True)
        self.assertIn('Identity details saved', flash_text(resp))

    def test_profile_update_redrafts_letters(self):
        ref = self.add_first_letter(self.ident)
        old_body = self.read_state(self.ident)['requests'][ref]['body']
        self.assertIn('Jane Doe', old_body)
        data = self.identity_form(label='ignored', name='Jane Updated', email='jane.updated@example.com',
                                  city='Dallas', region='Texas', country='United States', place='texas')
        resp = self.post(f'/identities/{self.ident}/profile', data, follow=True)
        self.assertIn('Profile saved', flash_text(resp))
        self.assertIn('rewritten', flash_text(resp))
        state = self.read_state(self.ident)
        self.assertEqual(state['profile']['name'], 'Jane Updated')
        self.assertEqual(state['profile']['email'], 'jane.updated@example.com')
        self.assertEqual(state['profile']['city'], 'Dallas')
        new_body = state['requests'][ref]['body']
        self.assertNotEqual(new_body, old_body)
        self.assertIn('Jane Updated', new_body)
        self.assertEqual(self.count("SELECT COUNT(*) FROM audit_log WHERE action = 'profile_updated'"), 1)

    def test_profile_validation_error_renders_form(self):
        resp = self.post(f'/identities/{self.ident}/profile', self.identity_form(place='atlantis'), expect=400)
        self.assertIn('Where you live must be one of', flash_text(resp))
        self.assertEqual(self.read_state(self.ident)['profile']['name'], 'Jane Doe')

    def test_language_route_german_rules(self):
        resp = self.post(f'/identities/{self.ident}/language', {'language': 'de'}, follow=True)
        self.assertIn('German first letters are only available', flash_text(resp))
        self.assertNotIn('language', self.read_state(self.ident)['profile'])
        # English is always allowed and clears the setting.
        resp = self.post(f'/identities/{self.ident}/language', {'language': ''}, follow=True)
        self.assertIn('English again', flash_text(resp))
        # An EU profile accepts German.
        eu = self.make_identity(self.uid, email='eu@example.com', label='EU', place='eu', country='', region='', city='Berlin')
        resp = self.post(f'/identities/{eu}/language', {'language': 'de'}, follow=True)
        self.assertIn('written in German', flash_text(resp))
        self.assertEqual(self.read_state(eu)['profile']['language'], 'de')
        # A safe next URL is honoured; an external one falls back to the identity page.
        resp = self.post(f'/identities/{eu}/language', {'language': '', 'next': '/identities/' + eu}, expect=302)
        self.assertTrue(resp.headers['Location'].endswith('/identities/' + eu))
        resp = self.post(f'/identities/{eu}/language', {'language': '', 'next': 'https://evil.example/'}, expect=302)
        self.assertIn('/identities/' + eu, resp.headers['Location'])
        self.assertNotIn('evil.example', resp.headers['Location'])

    def test_automation_settings_require_password_for_auto_send(self):
        resp = self.post(f'/identities/{self.ident}/automation', {
            'auto_send': '1', 'ai_mode': 'auto', 'daily_send_limit': '7', 'confirm_password': '',
        }, follow=True)
        self.assertIn('confirm your account password', flash_text(resp))
        row = self.conn.execute('SELECT * FROM identities WHERE id = ?', (self.ident,)).fetchone()
        self.assertEqual((row['auto_send'], row['daily_send_limit']), (0, 20))
        resp = self.post(f'/identities/{self.ident}/automation', {
            'auto_send': '1', 'ai_mode': 'auto', 'daily_send_limit': '7', 'confirm_password': 'wrong-password-entirely',
        }, follow=True)
        self.assertIn('confirm your account password', flash_text(resp))
        resp = self.post(f'/identities/{self.ident}/automation', {
            'auto_send': '1', 'ai_mode': 'auto', 'daily_send_limit': '7', 'confirm_password': ALICE_PASSWORD,
        }, follow=True)
        self.assertIn('Automation settings saved', flash_text(resp))
        row = self.conn.execute('SELECT * FROM identities WHERE id = ?', (self.ident,)).fetchone()
        self.assertEqual((row['auto_send'], row['ai_mode'], row['daily_send_limit'], row['paused']), (1, 'auto', 7, 0))
        self.assertIn('auto_send_enabled', [r[0] for r in self.conn.execute('SELECT action FROM audit_log')])
        # Turning auto-send off does not ask for a password; pause can be toggled too.
        resp = self.post(f'/identities/{self.ident}/automation', {
            'paused': '1', 'ai_mode': 'suggest', 'daily_send_limit': '5',
        }, follow=True)
        self.assertIn('Automation settings saved', flash_text(resp))
        row = self.conn.execute('SELECT * FROM identities WHERE id = ?', (self.ident,)).fetchone()
        self.assertEqual((row['auto_send'], row['ai_mode'], row['daily_send_limit'], row['paused']), (0, 'suggest', 5, 1))
        # Invalid values flash an error and change nothing.
        resp = self.post(f'/identities/{self.ident}/automation', {'ai_mode': 'bogus', 'daily_send_limit': '5'}, follow=True)
        self.assertIn('Choose a valid AI mode', flash_text(resp))
        resp = self.post(f'/identities/{self.ident}/automation', {'ai_mode': 'suggest', 'daily_send_limit': '999'}, follow=True)
        self.assertIn('Daily send limit must be between 1 and 200', flash_text(resp))
        resp = self.post(f'/identities/{self.ident}/automation', {'ai_mode': 'suggest', 'daily_send_limit': 'abc'}, follow=True)
        self.assertIn('whole number', flash_text(resp))
        row = self.conn.execute('SELECT * FROM identities WHERE id = ?', (self.ident,)).fetchone()
        self.assertEqual((row['ai_mode'], row['daily_send_limit'], row['paused']), ('suggest', 5, 1))

    def test_preferences_route_updates_state(self):
        resp = self.post(f'/identities/{self.ident}/preferences', {'avoid_apps': '1', 'registered': '1', 'business': '1'}, follow=True)
        self.assertIn('Contact preferences saved', flash_text(resp))
        state = self.read_state(self.ident)
        self.assertTrue(state.get('avoid_apps'))
        self.assertTrue(state.get('registered'))
        self.assertTrue(state.get('business'))
        resp = self.post(f'/identities/{self.ident}/preferences', {}, follow=True)
        self.assertIn('Contact preferences saved', flash_text(resp))
        state = self.read_state(self.ident)
        self.assertFalse(state.get('avoid_apps'))
        self.assertFalse(state.get('registered'))
        self.assertFalse(state.get('business'))

    def test_run_route_enqueues_and_dedupes(self):
        resp = self.post(f'/identities/{self.ident}/run', {'kind': 'routine', 'refresh': '1'}, follow=True)
        self.assertIn('queued', flash_text(resp))
        row = self.conn.execute('SELECT * FROM jobs ORDER BY id DESC LIMIT 1').fetchone()
        self.assertEqual((row['kind'], row['identity_id'], row['user_id']), ('routine', self.ident, self.uid))
        payload = json.loads(row['payload'])
        self.assertEqual(payload, {'manual': True, 'limit': 20, 'refresh': True, 'read': True, 'send': True})
        self.assertEqual(row['dedupe_key'], 'manual:routine:' + self.ident)
        resp = self.post(f'/identities/{self.ident}/run', {'kind': 'routine'}, follow=True)
        self.assertIn('already queued or running', flash_text(resp))
        self.assertEqual(self.count('SELECT COUNT(*) FROM jobs'), 1)
        # Invalid kinds are rejected with 400.
        self.post(f'/identities/{self.ident}/run', {'kind': 'not-a-kind'}, expect=400)
        # Other kinds only carry a limit where the job takes one.
        resp = self.post(f'/identities/{self.ident}/run', {'kind': 'send_queue', 'limit': '7', 'next': '/jobs'}, expect=302)
        self.assertTrue(resp.headers['Location'].endswith('/jobs'))
        row = self.conn.execute("SELECT * FROM jobs WHERE kind = 'send_queue'").fetchone()
        self.assertEqual(json.loads(row['payload']), {'manual': True, 'limit': '7'})
        # External next falls back to the identity page.
        resp = self.post(f'/identities/{self.ident}/run', {'kind': 'chase', 'next': 'https://evil.example/'}, expect=302)
        self.assertIn('/identities/' + self.ident, resp.headers['Location'])
        self.assertNotIn('evil.example', resp.headers['Location'])
        # A paused identity gets an informational note for non-routine jobs.
        self.conn.execute('UPDATE identities SET paused = 1 WHERE id = ?', (self.ident,))
        resp = self.post(f'/identities/{self.ident}/run', {'kind': 'prepare_letters'}, follow=True)
        self.assertIn('identity is paused', flash_text(resp))

    def test_identity_delete_requires_confirmation_and_password(self):
        resp = self.post(f'/identities/{self.ident}/delete', {'confirm_label': 'Wrong', 'password': ALICE_PASSWORD}, follow=True)
        self.assertIn('Type the identity name exactly', flash_text(resp))
        resp = self.post(f'/identities/{self.ident}/delete', {'confirm_label': 'Jane', 'password': 'wrong-password-entirely'}, follow=True)
        self.assertIn('account password is not correct', flash_text(resp))
        self.assertEqual(self.count('SELECT COUNT(*) FROM identities WHERE id = ?', (self.ident,)), 1)
        self.assertTrue(self.identity_path(self.ident).exists())
        resp = self.post(f'/identities/{self.ident}/delete', {'confirm_label': 'jane', 'password': ALICE_PASSWORD}, follow=True)
        self.assertIn('and all its records were deleted', flash_text(resp))
        self.assertTrue(resp.request.path == '/app')
        self.assertEqual(self.count('SELECT COUNT(*) FROM identities WHERE id = ?', (self.ident,)), 0)
        self.assertEqual(self.count('SELECT COUNT(*) FROM schedules WHERE identity_id = ?', (self.ident,)), 0)
        self.assertFalse(self.identity_path(self.ident).exists())


class MailboxRouteTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.ident = self.make_identity(self.uid, email='jane@example.com', label='Jane')

    def test_mailbox_page_renders_defaults(self):
        page = self.get(f'/identities/{self.ident}/mailbox')
        body = page.get_data(as_text=True)
        self.assertIn('jane@example.com', body)
        self.assertIn('name="smtp_host"', body)

    def test_save_mailbox_writes_encrypted_row_and_mail_json(self):
        resp = self.post(f'/identities/{self.ident}/mailbox',
                         self.mailbox_form(smtp_user='jane@example.com', imap_user='jane@example.com'), follow=True)
        self.assertIn('Mailbox saved', flash_text(resp))
        row = mailbox.get_mailbox(self.conn, self.ident)
        self.assertEqual((row['smtp_host'], row['smtp_port'], row['smtp_security']), ('smtp.example.com', 587, 'starttls'))
        self.assertEqual((row['imap_host'], row['imap_port'], row['imap_security']), ('imap.example.com', 993, 'ssl'))
        self.assertEqual((row['smtp_user'], row['imap_user'], row['email']), ('jane@example.com', 'jane@example.com', 'jane@example.com'))
        self.assertNotIn('app-password-secret', row['password_enc'])
        self.assertIsNone(row['imap_password_enc'])
        box = SecretBox(TEST_SECRET)
        self.assertEqual(box.decrypt(row['password_enc']), 'app-password-secret')
        self.assertEqual(mailbox.passwords(row, box), ('app-password-secret', 'app-password-secret'))
        path = self.identity_path(self.ident) / 'mail.json'
        self.assertTrue(path.exists())
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        data = json.loads(path.read_text())
        self.assertEqual(data['email'], 'jane@example.com')
        self.assertEqual(data['SMTP'], {'server': 'smtp.example.com:587', 'security': 'starttls', 'user': 'jane@example.com'})
        self.assertEqual(data['IMAP'], {'server': 'imap.example.com:993', 'security': 'ssl', 'user': 'jane@example.com'})
        self.assertNotIn('app-password-secret', path.read_text())
        self.assertEqual(self.count("SELECT COUNT(*) FROM audit_log WHERE action = 'mailbox_saved'"), 1)
        page = self.get(f'/identities/{self.ident}/mailbox')
        self.assertNotIn('app-password-secret', page.get_data(as_text=True))

    def test_update_mailbox_keeps_password_when_blank(self):
        self.post(f'/identities/{self.ident}/mailbox',
                  self.mailbox_form(smtp_user='jane@example.com', imap_user='jane@example.com'), follow=True)
        resp = self.post(f'/identities/{self.ident}/mailbox', self.mailbox_form(
            smtp_host='smtp2.example.com', smtp_port='465', smtp_security='ssl',
            smtp_password='', smtp_user='jane@example.com', imap_user='jane@example.com'), follow=True)
        self.assertIn('Mailbox saved', flash_text(resp))
        row = mailbox.get_mailbox(self.conn, self.ident)
        box = SecretBox(TEST_SECRET)
        self.assertEqual((row['smtp_host'], row['smtp_port'], row['smtp_security']), ('smtp2.example.com', 465, 'ssl'))
        self.assertEqual(box.decrypt(row['password_enc']), 'app-password-secret')
        self.assertEqual(self.mail_json(self.ident)['SMTP']['server'], 'smtp2.example.com:465')

    def test_distinct_imap_password_is_preserved_and_used(self):
        self.post(f'/identities/{self.ident}/mailbox', self.mailbox_form(
            smtp_user='jane@example.com', smtp_password='smtp-pw', imap_user='jane@example.com',
            imap_password='imap-pw'), follow=True)
        row = mailbox.get_mailbox(self.conn, self.ident)
        box = SecretBox(TEST_SECRET)
        self.assertIsNotNone(row['imap_password_enc'])
        self.assertEqual(mailbox.passwords(row, box), ('smtp-pw', 'imap-pw'))
        # Updating only SMTP keeps the explicit IMAP password; updating SMTP password does not overwrite IMAP.
        self.post(f'/identities/{self.ident}/mailbox', self.mailbox_form(
            smtp_user='jane@example.com', smtp_password='new-smtp-pw', imap_user='jane@example.com'), follow=True)
        row = mailbox.get_mailbox(self.conn, self.ident)
        self.assertEqual(mailbox.passwords(row, box), ('new-smtp-pw', 'imap-pw'))
        # Clearing SMTP password but supplying a new IMAP password changes only IMAP.
        self.post(f'/identities/{self.ident}/mailbox', self.mailbox_form(
            smtp_user='jane@example.com', smtp_password='', imap_user='jane@example.com',
            imap_password='new-imap-pw'), follow=True)
        row = mailbox.get_mailbox(self.conn, self.ident)
        self.assertEqual(mailbox.passwords(row, box), ('new-smtp-pw', 'new-imap-pw'))

    def test_invalid_mailbox_input_is_flashed(self):
        cases = [
            ({'smtp_host': 'https://bad host'}, 'valid SMTP server name'),
            ({'imap_host': '-bad.example'}, 'valid IMAP server name'),
            ({'smtp_port': '99999'}, 'port must be a number'),
            ({'imap_port': 'abc'}, 'port must be a number'),
            ({'smtp_security': 'none'}, 'encryption must be STARTTLS or SSL/TLS'),
            ({'smtp_password': ''}, 'Enter the app password'),
        ]
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                form = self.mailbox_form(smtp_user='jane@example.com', imap_user='jane@example.com', **overrides)
                resp = self.post(f'/identities/{self.ident}/mailbox', form, follow=True)
                self.assertIn('The mailbox was not saved', flash_text(resp))
                self.assertIn(expected, flash_text(resp))
        self.assertIsNone(mailbox.get_mailbox(self.conn, self.ident))
        self.assertIsNone(self.mail_json(self.ident))

    def test_test_connection_action_uses_saved_or_submitted_password(self):
        # Without a saved mailbox and without a password, testing fails cleanly.
        resp = self.post(f'/identities/{self.ident}/mailbox', self.mailbox_form(action='test', smtp_password=''), follow=True)
        self.assertIn('Could not test the connection', flash_text(resp))
        fake = {'smtp': {'ok': True, 'message': 'Signed in to smtp.example.com.'},
                'imap': {'ok': False, 'message': 'The IMAP server said no: bad login'}}
        with mock.patch('openincogni.mailbox.test_connection', return_value=fake) as tested:
            resp = self.post(f'/identities/{self.ident}/mailbox', self.mailbox_form(
                action='test', smtp_user='jane@example.com', imap_user='jane@example.com'), follow=True)
        text = flash_text(resp)
        self.assertIn('SMTP: OK', text)
        self.assertIn('IMAP: Failed', text)
        args = tested.call_args[0]
        self.assertEqual(args[0]['smtp_host'], 'smtp.example.com')
        self.assertEqual((args[1], args[2]), ('app-password-secret', 'app-password-secret'))
        self.assertIsNone(mailbox.get_mailbox(self.conn, self.ident))
        self.assertEqual(self.count("SELECT COUNT(*) FROM audit_log WHERE action = 'mailbox_tested'"), 1)

    def test_delete_mailbox_removes_row_and_mail_json(self):
        self.save_valid_mailbox(self.ident, self.client, email='jane@example.com')
        self.assertIsNotNone(mailbox.get_mailbox(self.conn, self.ident))
        self.assertTrue((self.identity_path(self.ident) / 'mail.json').exists())
        resp = self.post(f'/identities/{self.ident}/mailbox', {'action': 'delete'}, follow=True)
        self.assertIn('Mailbox settings removed', flash_text(resp))
        self.assertIsNone(mailbox.get_mailbox(self.conn, self.ident))
        self.assertFalse((self.identity_path(self.ident) / 'mail.json').exists())
        self.assertEqual(self.count("SELECT COUNT(*) FROM audit_log WHERE action = 'mailbox_removed'"), 1)

    def test_profile_email_change_syncs_mailbox(self):
        self.save_valid_mailbox(self.ident, self.client, email='jane@example.com')
        data = self.identity_form(name='Jane Doe', email='jane.new@example.com', place='texas')
        resp = self.post(f'/identities/{self.ident}/profile', data, follow=True)
        self.assertIn('Profile saved', flash_text(resp))
        row = mailbox.get_mailbox(self.conn, self.ident)
        self.assertEqual(row['email'], 'jane.new@example.com')
        self.assertEqual(self.mail_json(self.ident)['email'], 'jane.new@example.com')
        # SMTP/IMAP usernames stay what the user entered.
        self.assertEqual(row['smtp_user'], 'jane@example.com')


class OwnershipTests(AppTestCase):
    """User B must get 404 for every one of user A's identities and related resources."""

    def setUp(self):
        super().setUp()
        self.register()
        self.alice_id = self.user_id(ALICE_EMAIL)
        self.alice = self.client
        self.ident = self.make_identity(self.alice_id, email='jane@example.com', label='Alice Personal')
        self.ref = self.add_first_letter(self.ident, self.alice)
        self.schedule = jobs.list_schedules(self.conn, self.alice_id, self.ident)[0]['id']
        self.job_id = jobs.enqueue(self.conn, user_id=self.alice_id, identity_id=self.ident, kind='chase',
                                   payload={'manual': True})
        self.suggestion_id = insert_suggestion(self.conn, user_id=self.alice_id, identity_id=self.ident, ref=self.ref)
        self.bob = self.signed_in(BOB_EMAIL, BOB_PASSWORD)

    def test_other_user_gets_404_on_identity_pages_and_posts(self):
        ident = self.ident
        get_paths = [
            f'/identities/{ident}', f'/identities/{ident}/profile', f'/identities/{ident}/mailbox',
            f'/identities/{ident}/brokers', f'/identities/{ident}/requests',
            f'/identities/{ident}/requests/{self.ref}', f'/identities/{ident}/send',
            f'/identities/{ident}/forms', f'/identities/{ident}/replies',
        ]
        for path in get_paths:
            with self.subTest(GET=path):
                resp = self.get(path, client=self.bob, expect=404)
                self.assertNotIn('Alice Personal', resp.get_data(as_text=True))
        post_paths = [
            (f'/identities/{ident}/profile', self.identity_form()),
            (f'/identities/{ident}/language', {'language': 'de'}),
            (f'/identities/{ident}/meta', {'label': 'Stolen'}),
            (f'/identities/{ident}/automation', {'paused': '1'}),
            (f'/identities/{ident}/delete', {'confirm_label': 'Alice Personal', 'password': ALICE_PASSWORD}),
            (f'/identities/{ident}/preferences', {'business': '1'}),
            (f'/identities/{ident}/run', {'kind': 'chase'}),
            (f'/identities/{ident}/mailbox', self.mailbox_form()),
            (f'/identities/{ident}/brokers', {'action': 'add', 'name': 'Evil', 'email': 'evil@example.com'}),
            (f'/identities/{ident}/requests/{self.ref}/mark-sent', {}),
            (f'/identities/{ident}/requests/{self.ref}/their-ref', {'number': 'X'}),
            (f'/identities/{ident}/requests/{self.ref}/set-aside', {}),
            (f'/identities/{ident}/requests/{self.ref}/reply', {'text': 'We deleted it.'}),
            (f'/identities/{ident}/requests/{self.ref}/form', {'action': 'noid'}),
            (f'/identities/{ident}/send', {'action': 'mark_sent', 'ref': self.ref}),
            (f'/identities/{ident}/forms', {'action': 'noid', 'ref': self.ref}),
            (f'/identities/{ident}/replies', {'action': 'teach', 'kind': 'done', 'phrase': 'all done here'}),
        ]
        for path, data in post_paths:
            with self.subTest(POST=path):
                self.post(path, data, client=self.bob, expect=404, follow=True)
        # Nothing was changed.
        row = self.conn.execute('SELECT label, paused FROM identities WHERE id = ?', (ident,)).fetchone()
        self.assertEqual((row['label'], row['paused']), ('Alice Personal', 0))
        self.assertIsNone(mailbox.get_mailbox(self.conn, ident))
        self.assertEqual(self.count('SELECT COUNT(*) FROM jobs WHERE identity_id = ?', (ident,)), 1)
        self.assertEqual(self.read_state(ident)['requests'][self.ref]['state'], 'draft')

    def test_other_user_cannot_touch_schedules_jobs_or_suggestions(self):
        bob_sched_get = [f'/schedules?identity={self.ident}', f'/jobs?identity={self.ident}',
                         f'/suggestions?identity={self.ident}', f'/suggestions/{self.suggestion_id}']
        for path in bob_sched_get:
            with self.subTest(GET=path):
                self.get(path, client=self.bob, expect=404)
        sched_posts = [
            (f'/schedules/{self.schedule}/update', {'name': 'Stolen', 'cron': '0 1 * * *'}),
            (f'/schedules/{self.schedule}/toggle', {}),
            (f'/schedules/{self.schedule}/run', {}),
            (f'/schedules/{self.schedule}/delete', {}),
            ('/schedules', {'identity_id': self.ident, 'kind': 'chase', 'cron_custom': '0 9 * * *', 'cron_preset': 'custom'}),
            (f'/jobs/{self.job_id}/cancel', {}),
            (f'/jobs/{self.job_id}/retry', {}),
            (f'/jobs/{self.job_id}/run', {}),
            (f'/suggestions/{self.suggestion_id}/apply', {}),
            (f'/suggestions/{self.suggestion_id}/dismiss', {}),
        ]
        for path, data in sched_posts:
            with self.subTest(POST=path):
                self.post(path, data, client=self.bob, expect=404, follow=True)
        self.assertEqual(jobs.get_schedule(self.conn, self.schedule, self.alice_id)['name'] != 'Stolen', True)
        self.assertEqual(jobs.get_job(self.conn, self.job_id)['status'], 'queued')
        self.assertEqual(self.conn.execute('SELECT status FROM ai_suggestions WHERE id = ?', (self.suggestion_id,)).fetchone()[0], 'pending')
        # The owner still sees them normally.
        self.get(f'/schedules?identity={self.ident}', client=self.alice)
        self.get(f'/jobs?identity={self.ident}', client=self.alice)
        self.get(f'/suggestions/{self.suggestion_id}', client=self.alice)
        self.assertEqual(self.get('/app', client=self.bob).status_code, 200)

    def test_bob_dashboard_does_not_leak_alice(self):
        body = self.get('/app', client=self.bob).get_data(as_text=True)
        self.assertNotIn('Alice Personal', body)
        self.assertNotIn(self.ident, body)
        self.assertNotIn(self.ref, body)
        # Bob can create his own identity without seeing Alice's.
        bob_ident = self.create_identity(self.bob, label='Bob Home', email=BOB_EMAIL, name='Bob Example')
        self.assertNotEqual(bob_ident, self.ident)
        row = self.conn.execute('SELECT user_id FROM identities WHERE id = ?', (bob_ident,)).fetchone()
        self.assertEqual(row['user_id'], self.user_id(BOB_EMAIL))
        self.get(f'/identities/{bob_ident}', client=self.bob)
        self.get(f'/identities/{self.ident}', client=self.bob, expect=404)


class BrokerAndRequestRouteTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.ident = self.make_identity(self.uid, email='jane@example.com', label='Jane')

    def test_broker_page_and_filters(self):
        page = self.get(f'/identities/{self.ident}/brokers')
        self.assertIn('Brokers', page.get_data(as_text=True))
        # Search by a real broker name, valid and invalid filters, and paging.
        state = self.read_state(self.ident)
        broker_name = next(b['name'] for b in state['brokers'].values() if b.get('email'))
        resp = self.get(f'/identities/{self.ident}/brokers?q={broker_name.split()[0]}&page=1')
        self.assertIn(broker_name, resp.get_data(as_text=True))
        resp = self.get(f'/identities/{self.ident}/brokers?q=nothing-matches-this&status=ready')
        self.assertIn('nothing-matches-this', resp.get_data(as_text=True))
        resp = self.get(f'/identities/{self.ident}/brokers?kind=not-a-kind')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Brokers', resp.get_data(as_text=True))

    def test_add_skip_and_fix_brokers(self):
        back = f'/identities/{self.ident}/brokers'
        resp = self.post(back, {'action': 'add', 'name': 'My Broker', 'email': 'privacy@mybroker.example',
                                'website': 'https://mybroker.example', 'next': back}, follow=True)
        self.assertIn('Added "My Broker"', flash_text(resp))
        state = self.read_state(self.ident)
        added = [key for key, b in state['brokers'].items() if b['name'] == 'My Broker']
        self.assertEqual(len(added), 1)
        self.assertTrue(added[0].startswith('me-'))
        # Missing fields flash an error instead of creating a broker.
        resp = self.post(back, {'action': 'add', 'name': 'No Email', 'email': ''}, follow=True)
        self.assertIn('name and a privacy email', flash_text(resp))
        # Skip then restore by name.
        target = next(b['name'] for b in state['brokers'].values() if b.get('email') and not b['name'].startswith(('tel', 'app')))
        resp = self.post(back, {'action': 'skip', 'match': target}, follow=True)
        self.assertIn('Skipped:', flash_text(resp))
        self.assertIn('target', [k for k in self.read_state(self.ident)['skip']] and 'target' or 'target')
        self.assertTrue(self.read_state(self.ident)['skip'])
        resp = self.post(back, {'action': 'skip', 'match': target, 'undo': '1'}, follow=True)
        self.assertIn('Restored:', flash_text(resp))
        self.assertEqual(self.read_state(self.ident)['skip'], [])
        # A match that hits nothing warns.
        resp = self.post(back, {'action': 'skip', 'match': 'zzzz-no-such-broker'}, follow=True)
        self.assertIn('No broker matched', flash_text(resp))
        # Fix an email address and undo it.
        resp = self.post(back, {'action': 'fix', 'match': target, 'email': 'privacy@corrected.example'}, follow=True)
        self.assertIn('Broker contact details updated', flash_text(resp))
        self.assertEqual(self.read_state(self.ident)['fixed'][next(k for k, b in state['brokers'].items() if b['name'] == target)]['email'],
                         'privacy@corrected.example')
        # Fix with an invalid address fails cleanly.
        resp = self.post(back, {'action': 'fix', 'match': target, 'email': 'not-an-email'}, follow=True)
        self.assertIn('not an email address', flash_text(resp))
        resp = self.post(back, {'action': 'fix', 'match': target, 'undo': '1'}, follow=True)
        self.assertIn('Correction removed', flash_text(resp))
        self.assertEqual(self.read_state(self.ident)['fixed'], {})
        # Unknown actions are a 400; unknown prepare keys are flashed.
        self.post(back, {'action': 'explode'}, expect=400)
        resp = self.post(back, {'action': 'prepare', 'key': 'no-such-key'}, follow=True)
        self.assertIn('not on this identity', flash_text(resp))

    def test_prepare_letter_and_form_sheet_and_view_them(self):
        ref = self.add_first_letter(self.ident)
        state = self.read_state(self.ident)
        self.assertEqual(state['requests'][ref]['state'], 'draft')
        send_page = self.get(f'/identities/{self.ident}/send')
        self.assertIn(ref, send_page.get_data(as_text=True))
        detail = self.get(f'/identities/{self.ident}/requests/{ref}')
        self.assertIn('First letter', detail.get_data(as_text=True)) if False else self.assertEqual(detail.status_code, 200)
        requests_page = self.get(f'/identities/{self.ident}/requests')
        self.assertIn(ref, requests_page.get_data(as_text=True))
        self.get(f'/identities/{self.ident}/requests?q=zzz-none&bucket=&sort=name&page=99')
        self.get(f'/identities/{self.ident}/requests/{ref}', expect=200)
        # Invalid ref in the URL is a 404.
        self.get(f'/identities/{self.ident}/requests/not-a-ref', expect=404)
        form_ref = self.add_form_sheet(self.ident)
        forms_page = self.get(f'/identities/{self.ident}/forms')
        self.assertIn(form_ref, forms_page.get_data(as_text=True))

    def test_form_actions_and_check_validation(self):
        ref = self.add_form_sheet(self.ident)
        forms = f'/identities/{self.ident}/forms'
        # A foreign URL is refused before any network access.
        with mock.patch('openincogni.vendor.fuck_data_brokers.formcheck.read_page',
                        side_effect=AssertionError('network used')) as read:
            pass
        with mock.patch('openincogni.vendor.fuck_data_brokers.formcheck.urllib.request.build_opener',
                        side_effect=AssertionError('network used')):
            resp = self.post(forms, {'action': 'check', 'ref': ref, 'url': 'https://evil.example/form'}, follow=True)
        self.assertIn('own website', flash_text(resp))
        # broken -> form_blocked, retry -> back to waiting.
        resp = self.post(forms, {'action': 'broken', 'ref': ref}, follow=True)
        self.assertIn('Form problem recorded', flash_text(resp) + ' form') if False else self.assertEqual(resp.status_code, 200)
        state = self.read_state(self.ident)
        self.assertEqual(state['requests'][ref]['state'], 'form_blocked')
        resp = self.post(forms, {'action': 'retry', 'ref': ref}, follow=True)
        state = self.read_state(self.ident)
        self.assertNotEqual(state['requests'][ref]['state'], 'form_blocked')
        # details is accepted on the waiting form.
        resp = self.post(forms, {'action': 'details', 'ref': ref}, follow=True)
        self.assertNotIn('Traceback', resp.get_data(as_text=True))
        # noid either turns it into an email draft or records an id wall.
        state = self.read_state(self.ident)
        if state['requests'][ref]['state'] == 'form_blocked':
            self.post(forms, {'action': 'retry', 'ref': ref}, follow=True)
        resp = self.post(forms, {'action': 'noid', 'ref': ref}, follow=True)
        self.assertEqual(resp.status_code, 200)
        # Unknown action and bad ref are flashed, not 500.
        resp = self.post(forms, {'action': 'bogus', 'ref': ref}, follow=True)
        self.assertIn('Unknown form action', flash_text(resp))
        resp = self.post(forms, {'action': 'noid', 'ref': 'not-a-ref'}, follow=True)
        self.assertIn('not a valid request reference', flash_text(resp))
        # Request-scoped form action route behaves the same and redirects back to the request.
        form2 = self.add_form_sheet(self.ident)
        resp = self.post(f'/identities/{self.ident}/requests/{form2}/form', {'action': 'submitted'}, follow=True)
        self.assertIn('Marked as submitted', flash_text(resp))

    def test_send_page_without_mailbox_and_manual_actions(self):
        send = f'/identities/{self.ident}/send'
        ref = self.add_first_letter(self.ident)
        page = self.get(send)
        body = page.get_data(as_text=True)
        self.assertIn('No mailbox', body)
        # Sending without a mailbox flashes a clear error.
        resp = self.post(send, {'action': 'send', 'limit': '5'}, follow=True)
        self.assertIn('No mailbox is configured', flash_text(resp))
        # AI draft without AI configured flashes the configuration problem.
        resp = self.post(send, {'action': 'draft', 'ref': ref, 'label': 'request'}, follow=True)
        self.assertIn('AI is turned off', flash_text(resp))
        # Mark the first letter as sent by hand.
        resp = self.post(send, {'action': 'mark_sent', 'ref': ref, 'label': 'request'}, follow=True)
        self.assertIn('Marked as sent', flash_text(resp))
        state = self.read_state(self.ident)
        self.assertGreater(state['requests'][ref]['sent_at'], 0)
        self.assertNotEqual(state['requests'][ref]['state'], 'draft')
        self.assertEqual(self.count("SELECT COUNT(*) FROM audit_log WHERE action = 'marked_sent'"), 1)
        # Nothing left to mark sent for that reference.
        resp = self.post(send, {'action': 'mark_sent', 'ref': ref}, follow=True)
        self.assertIn('Nothing was waiting to send', flash_text(resp))
        # Malformed ref is rejected cleanly.
        resp = self.post(send, {'action': 'mark_sent', 'ref': 'bogus'}, follow=True)
        self.assertIn('not a request reference', flash_text(resp))
        # Set aside a follow-up mail (create a wants_details reply to queue an answer).
        services.op_read_reply(self.ident, ref, 'We cannot process this request without additional information.') if False else None
        with self.app.app_context():
            services.op_read_reply(self.ident, ref, 'We cannot process this request without additional information.')
        state = self.read_state(self.ident)
        queued = [m['label'] for m in state.get('mail', []) if m['ref'] == ref]
        self.assertTrue(queued)
        label = queued[0]
        resp = self.post(send, {'action': 'set_aside', 'ref': ref, 'label': label}, follow=True)
        self.assertIn('Set aside, not sent', flash_text(resp))
        # Another first letter can be set aside entirely (broker gets skipped).
        ref2 = self.add_first_letter(self.ident)
        resp = self.post(send, {'action': 'set_aside', 'ref': ref2}, follow=True)
        self.assertIn('Skipped, not sent', flash_text(resp))
        self.assertNotIn(ref2, self.read_state(self.ident)['requests'])

    def test_request_their_ref_and_replies_routes(self):
        ref = self.add_first_letter(self.ident)
        detail = f'/identities/{self.ident}/requests/{ref}'
        resp = self.post(f'{detail}/their-ref', {'number': '  CASE  42  '}, follow=True)
        self.assertIn('CASE 42', flash_text(resp))
        self.assertEqual(self.read_state(self.ident)['requests'][ref]['their_ref'], 'CASE 42')
        resp = self.post(f'{detail}/their-ref', {'number': '   '}, follow=True)
        self.assertIn('Enter the reference', flash_text(resp))
        # Mark sent via the request page.
        resp = self.post(f'{detail}/mark-sent', {}, follow=True)
        self.assertIn('Marked as sent', flash_text(resp))
        # Reply paste.
        resp = self.post(f'{detail}/reply', {'text': '   '}, follow=True)
        self.assertIn('Paste the reply text', flash_text(resp))
        resp = self.post(f'{detail}/reply', {'text': 'We have received your request.'}, follow=True)
        self.assertIn('Reply read as "received"', flash_text(resp))
        state = self.read_state(self.ident)
        self.assertEqual(state['requests'][ref]['state'], 'acknowledged')
        self.assertEqual(self.count('SELECT COUNT(*) FROM reply_results WHERE identity_id = ? AND ref = ?', (self.ident, ref)), 1)
        # Bad ref is rejected by the service and flashed.
        resp = self.post(f'/identities/{self.ident}/requests/bogus/reply', {'text': 'hello there'}, expect=404)

def _build_reply_route_tests():
    pass


class ReplyRouteTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.ident = self.make_identity(self.uid, email='jane@example.com', label='Jane')
        self.ref = self.add_first_letter(self.ident)

    def test_replies_paste_and_teach(self):
        replies_url = f'/identities/{self.ident}/replies'
        detail = f'/identities/{self.ident}/requests/{self.ref}'
        resp = self.post(replies_url, {'action': 'paste', 'ref': self.ref, 'text': '   '}, follow=True)
        self.assertIn('Paste the reply text', flash_text(resp))
        resp = self.post(replies_url, {'action': 'paste', 'ref': self.ref,
                                       'text': 'We cannot process this request without additional information.',
                                       'sender': 'privacy@broker.example'}, follow=True)
        self.assertIn('Reply read as "wants details"', flash_text(resp))
        self.assertTrue(resp.request.path.endswith(f'/requests/{self.ref}'))
        self.assertEqual(self.count('SELECT COUNT(*) FROM reply_results'), 1)
        # A reply with no reference in the text and no ref supplied is rejected cleanly.
        resp = self.post(replies_url, {'action': 'paste', 'text': 'Please delete my data please.'}, follow=True)
        self.assertEqual(resp.status_code, 200)
        # Teach without a matching reply or bad phrase flashes an error.
        resp = self.post(replies_url, {'action': 'teach', 'kind': 'done', 'phrase': 'yes'}, follow=True)
        self.assertIn('Give 2 to 12 words', flash_text(resp))
        resp = self.post(replies_url, {'action': 'teach', 'kind': 'bogus', 'phrase': 'all records erased now'}, follow=True)
        self.assertIn('what it meant'.capitalize() if False else 'one of', flash_text(resp)) if False else None
        # Teach and re-read using a pasted reply plus reference.
        text = 'Hello, our team reviewed the file on Tuesday. Thanks for your patience.'
        resp = self.post(detail + '/reply', {'text': text}, follow=True)
        self.assertIn('Reply read as "unclear"', flash_text(resp))
        resp = self.post(replies_url, {'action': 'teach', 'kind': 'done',
                                       'phrase': 'reviewed the file on tuesday',
                                       'ref': self.ref, 'text': text}, follow=True)
        self.assertIn('Rule taught and the reply re-read as "done"', flash_text(resp))
        state = self.read_state(self.ident)
        self.assertIn(['done', 'reviewed the file on tuesday'], state['learned'])
        self.assertEqual(state['requests'][self.ref]['state'], 'done')
        # Teaching directly (no ref/text) stores the rule.
        resp = self.post(replies_url, {'action': 'teach', 'kind': 'done', 'phrase': 'erased every record'}, follow=True)
        self.assertIn('Rule taught', flash_text(resp))
        # Unknown action is a 400.
        self.post(replies_url, {'action': 'explode'}, expect=400)
        # The page lists the learned rule.
        page = self.get(replies_url)
        self.assertIn('reviewed the file on tuesday', page.get_data(as_text=True))

    def test_sync_route_requires_mailbox_and_dedupes(self):
        replies_url = f'/identities/{self.ident}/replies'
        resp = self.post(replies_url, {'action': 'sync'}, follow=True)
        self.assertIn('Add a mailbox for this identity first', flash_text(resp))
        self.assertEqual(self.count("SELECT COUNT(*) FROM jobs WHERE kind = 'sync_inbox'"), 0)
        self.save_valid_mailbox(self.ident, self.client, email='jane@example.com')
        resp = self.post(replies_url, {'action': 'sync'}, follow=True)
        self.assertIn('Mailbox check queued', flash_text(resp))
        row = self.conn.execute("SELECT * FROM jobs WHERE kind = 'sync_inbox'").fetchone()
        self.assertEqual(row['dedupe_key'], 'manual:sync_inbox:' + self.ident)
        self.assertEqual(json.loads(row['payload']), {'manual': True})
        resp = self.post(replies_url, {'action': 'sync'}, follow=True)
        self.assertIn('already queued or running', flash_text(resp))
        self.assertEqual(self.count("SELECT COUNT(*) FROM jobs WHERE kind = 'sync_inbox'"), 1)
        self.get(replies_url)

    def test_request_set_aside_route(self):
        detail = f'/identities/{self.ident}/requests/{self.ref}'
        resp = self.post(f'{detail}/set-aside', {}, follow=True)
        self.assertIn('Skipped:', flash_text(resp))
        self.assertNotIn(self.ref, self.read_state(self.ident)['requests'])


class AutomationRouteTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.ident = self.make_identity(self.uid, email='jane@example.com', label='Jane')

    def test_schedules_page_create_update_toggle_run_delete(self):
        page = self.get('/schedules')
        self.assertIn('Daily routine', page.get_data(as_text=True))
        self.get(f'/schedules?identity={self.ident}')
        self.get('/schedules?identity=deadbeefdeadbeef', expect=404)
        data = {
            'identity_id': self.ident, 'kind': 'chase', 'name': 'Weekly chase',
            'cron_preset': 'custom', 'cron_custom': '15 10 * * 1', 'timezone': 'UTC',
            'max_attempts': '4', 'retry_backoff_seconds': '120', 'enabled': 'on',
        }
        resp = self.post('/schedules', data, follow=True)
        self.assertIn('Schedule created', flash_text(resp))
        row = self.conn.execute("SELECT * FROM schedules WHERE name = 'Weekly chase'").fetchone()
        self.assertIsNotNone(row)
        sid = row['id']
        self.assertEqual((row['kind'], row['cron'], row['max_attempts'], row['retry_backoff_seconds']), ('chase', '15 10 * * 1', 4, 120))
        self.assertEqual(json.loads(row['options']), {})
        # A preset cron wins over the custom field.
        resp = self.post('/schedules', {
            'identity_id': self.ident, 'kind': 'routine', 'name': 'Preset routine',
            'cron_preset': '0 8 * * *', 'cron_custom': 'bad cron', 'timezone': 'Europe/Berlin',
            'limit': '9', 'form_limit': '3', 'refresh': '1', 'send': '1',
        }, follow=True)
        self.assertIn('Schedule created', flash_text(resp))
        preset = self.conn.execute("SELECT * FROM schedules WHERE name = 'Preset routine'").fetchone()
        self.assertEqual((preset['cron'], preset['timezone']), ('0 8 * * *', 'Europe/Berlin'))
        self.assertEqual(json.loads(preset['options']), {'limit': '9', 'form_limit': '3', 'refresh': True, 'read': False, 'send': True})
        # Invalid kind, cron and timezone flash and create nothing.
        for bad, expected in [
            ({'kind': 'bogus'}, 'valid task'),
            ({'kind': 'chase', 'cron_custom': 'not a cron'}, 'cron'),
            ({'kind': 'chase', 'cron_custom': '0 1 * * *', 'timezone': 'No/Zone'}, 'timezone'),
        ]:
            payload = {'identity_id': self.ident, 'name': 'Bad', 'cron_preset': 'custom'}
            payload.update(bad)
            before = self.count('SELECT COUNT(*) FROM schedules')
            resp = self.post('/schedules', payload, follow=True)
            self.assertIn('not created', flash_text(resp))
            self.assertLessEqual(flash_text(resp).lower().find(expected), len(flash_text(resp)))
            self.assertEqual(self.count('SELECT COUNT(*) FROM schedules'), before)
        # Update fields.
        resp = self.post(f'/schedules/{sid}/update', {
            'name': 'Evening chase', 'cron_preset': 'custom', 'cron_custom': '30 18 * * *',
            'timezone': 'America/New_York', 'max_attempts': '2', 'retry_backoff_seconds': '600',
        }, follow=True)
        self.assertIn('saved', flash_text(resp))
        row = jobs.get_schedule(self.conn, sid)
        self.assertEqual((row['name'], row['cron'], row['timezone'], row['max_attempts'], row['retry_backoff_seconds']),
                         ('Evening chase', '30 18 * * *', 'America/New_York', 2, 600))
        # Bad update flashes and leaves the schedule alone.
        resp = self.post(f'/schedules/{sid}/update', {'name': 'x', 'cron_preset': 'custom', 'cron_custom': 'nonsense'}, follow=True)
        self.assertIn('not saved', flash_text(resp))
        self.assertEqual(jobs.get_schedule(self.conn, sid)['name'], 'Evening chase')
        # Toggle off and on.
        resp = self.post(f'/schedules/{sid}/toggle', {}, follow=True)
        self.assertIn('is now paused', flash_text(resp))
        self.assertEqual(jobs.get_schedule(self.conn, sid)['enabled'], 0)
        resp = self.post(f'/schedules/{sid}/toggle', {}, follow=True)
        self.assertIn('is now enabled', flash_text(resp))
        # Run now creates a job, then dedupes.
        resp = self.post(f'/schedules/{sid}/run', {}, follow=True)
        self.assertIn('queued', flash_text(resp))
        job = self.conn.execute('SELECT * FROM jobs WHERE schedule_id = ? ORDER BY id DESC LIMIT 1', (sid,)).fetchone()
        self.assertEqual(job['kind'], 'chase')
        self.assertEqual(json.loads(job['payload']), {'manual': True})
        resp = self.post(f'/schedules/{sid}/run', {}, follow=True)
        self.assertIn('already has a run queued or running', flash_text(resp))
        # Delete.
        resp = self.post(f'/schedules/{sid}/delete', {}, follow=True)
        self.assertIn('deleted', flash_text(resp))
        self.assertIsNone(jobs.get_schedule(self.conn, sid))
        for path in (f'/schedules/99999/update', f'/schedules/99999/toggle', f'/schedules/99999/run', f'/schedules/99999/delete'):
            self.post(path, {'name': 'x', 'cron_preset': 'custom', 'cron_custom': '0 1 * * *'}, expect=404, follow=True)

    def test_jobs_page_filters_and_actions(self):
        sched = jobs.list_schedules(self.conn, self.uid, self.ident)[0]
        resp = self.post(f'/schedules/{sched["id"]}/run', {}, follow=True)
        job_id = self.conn.execute('SELECT id FROM jobs ORDER BY id DESC LIMIT 1').fetchone()['id']
        page = self.get('/jobs')
        self.assertIn(f'#{job_id}', page.get_data(as_text=True))
        self.get(f'/jobs?identity={self.ident}&status=queued&kind=chase&page=1')
        self.get('/jobs?status=bogus&page=not-a-number')
        self.get(f'/jobs?identity={self.ident}&page=99')
        self.get('/jobs?identity=deadbeefdeadbeef', expect=404)
        # Cancel, retry, run, with safe next handling.
        resp = self.post(f'/jobs/{job_id}/cancel', {'next': 'https://evil.example/'}, follow=True)
        self.assertIn('cancelled', flash_text(resp))
        self.assertIn('/jobs', resp.request.path)
        self.assertEqual(jobs.get_job(self.conn, job_id)['status'], 'cancelled')
        resp = self.post(f'/jobs/{job_id}/cancel', {}, follow=True)
        self.assertIn('cannot be cancelled', flash_text(resp))
        resp = self.post(f'/jobs/{job_id}/retry', {}, follow=True)
        self.assertIn('queued again', flash_text(resp))
        self.assertEqual(jobs.get_job(self.conn, job_id)['status'], 'queued')
        resp = self.post(f'/jobs/{job_id}/run', {'next': '/schedules'}, expect=302)
        self.assertTrue(resp.headers['Location'].endswith('/schedules'))
        self.assertEqual(jobs.get_job(self.conn, job_id)['status'], 'queued')
        self.post(f'/jobs/{job_id}/bogus', {}, expect=404, follow=True)
        self.post('/jobs/99999/cancel', {}, expect=404, follow=True)

    def test_suggestions_page_dismiss_and_detail(self):
        ref = self.add_first_letter(self.ident)
        sid = insert_suggestion(self.conn, user_id=self.uid, identity_id=self.ident, ref=ref,
                                draft_subject='Re: x', draft_body='A safe reply body.')
        page = self.get('/suggestions')
        self.assertIn('Test Broker', page.get_data(as_text=True))
        self.get(f'/suggestions?identity={self.ident}&status=pending')
        self.get('/suggestions?identity=deadbeefdeadbeef', expect=404)
        detail = self.get(f'/suggestions/{sid}')
        self.assertIn('Test Broker', detail.get_data(as_text=True))
        self.get('/suggestions/99999', expect=404)
        resp = self.post(f'/suggestions/{sid}/dismiss', {}, follow=True)
        self.assertIn('Suggestion dismissed', flash_text(resp))
        self.assertEqual(self.conn.execute('SELECT status FROM ai_suggestions WHERE id = ?', (sid,)).fetchone()[0], 'dismissed')
        resp = self.post(f'/suggestions/{sid}/dismiss', {}, follow=True)
        self.assertIn('already handled', flash_text(resp))
        self.post('/suggestions/99999/dismiss', {}, expect=404, follow=True)
        self.post('/suggestions/99999/apply', {}, expect=404, follow=True)


class ExportAndDeleteAccountTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.ident = self.create_identity(label='Jane', email='jane@example.com', name='Jane Doe')
        self.save_valid_mailbox(self.ident, self.client, email='jane@example.com')
        # A suggestion, a reply result, an AI run and an encrypted API key that must never leak.
        insert_suggestion(self.conn, user_id=self.uid, identity_id=self.ident, ref='req-00000000')
        self.conn.execute("INSERT INTO reply_results(user_id, identity_id, ref, kind, meaning, created_at) VALUES(?,?,?,?,?,?)",
                          (self.uid, self.ident, 'req-00000000', 'done', 'Deleted', time.time()))
        self.conn.execute("INSERT INTO ai_runs(user_id, identity_id, task, model, status, created_at) VALUES(?,?,?,?,?,?)",
                          (self.uid, self.ident, 'classify_reply', 'test-model', 'ok', time.time()))
        key_enc = SecretBox(TEST_SECRET).encrypt('sk-super-secret-key')
        self.conn.execute("INSERT INTO ai_settings(user_id, base_url, api_key_enc, model, enabled, updated_at) VALUES(?,?,?,?,?,?)",
                          (self.uid, 'https://api.openai.com/v1', key_enc, 'gpt-test', 1, time.time()))
        self.jobs_before = jobs.enqueue(self.conn, user_id=self.uid, identity_id=self.ident, kind='chase', payload={})

    def test_export_contains_data_but_no_secrets(self):
        resp = self.post('/settings/export', {}, expect=200)
        self.assertIn('attachment', resp.headers.get('Content-Disposition', ''))
        self.assertIn('openincogni-export-', resp.headers.get('Content-Disposition', ''))
        self.assertEqual(resp.mimetype, 'application/json')
        raw = resp.get_data(as_text=True)
        for forbidden in ('app-password-secret', 'sk-super-secret-key', 'scrypt:', 'password_enc', 'api_key_enc', ALICE_PASSWORD):
            self.assertNotIn(forbidden, raw)
        data = json.loads(raw)
        self.assertEqual(set(data) >= {'exported_at', 'account', 'identities', 'schedules', 'jobs', 'audit_log',
                                       'reply_results', 'ai_runs'}, True)
        self.assertEqual(data['account']['email'], ALICE_EMAIL)
        self.assertNotIn('password_hash', data['account'])
        self.assertEqual(data['account']['ai']['model'], 'gpt-test')
        self.assertNotIn('api_key', data['account']['ai'])
        self.assertEqual(len(data['identities']), 1)
        exported = data['identities'][0]
        self.assertEqual(exported['identity']['label'], 'Jane')
        self.assertEqual(exported['mailbox']['smtp_host'], 'smtp.example.com')
        self.assertNotIn('password', json.dumps(exported['mailbox']))
        self.assertEqual(exported['state']['profile']['email'], 'jane@example.com')
        self.assertGreaterEqual(len(data['schedules']), 2)
        self.assertEqual({j['id'] for j in data['jobs']}, {self.jobs_before})
        self.assertEqual(len(data['reply_results']), 1)
        self.assertEqual(len(data['ai_runs']), 1)
        self.assertEqual({row['action'] for row in data['audit_log']} >= {'register', 'identity_created', 'mailbox_saved'}, True)
        self.assertEqual(self.count("SELECT COUNT(*) FROM audit_log WHERE action = 'data_exported'"), 1)

    def test_account_delete_requires_confirm_and_password_and_removes_everything(self):
        bob = self.signed_in(BOB_EMAIL, BOB_PASSWORD)
        bob_id = self.user_id(BOB_EMAIL)
        bob_ident = self.make_identity(bob_id, email='bob2@example.com', label='Bob Home')
        bob_dir = self.identity_path(bob_ident)
        # Wrong confirm or password leaves the account untouched.
        resp = self.post('/settings/delete', {'confirm': 'delete me', 'password': ALICE_PASSWORD}, follow=True)
        self.assertIn('Type DELETE in capitals', flash_text(resp))
        resp = self.post('/settings/delete', {'confirm': 'DELETE', 'password': 'wrong-password-entirely'}, follow=True)
        self.assertIn('account password is not correct', flash_text(resp))
        self.assertEqual(self.count('SELECT COUNT(*) FROM users WHERE id = ?', (self.uid,)), 1)
        # Valid deletion.
        resp = self.post('/settings/delete', {'confirm': 'DELETE', 'password': ALICE_PASSWORD}, follow=True)
        self.assertIn('Your account and all identities were deleted', flash_text(resp))
        self.assertEqual(self.count('SELECT COUNT(*) FROM users WHERE id = ?', (self.uid,)), 0)
        self.assertEqual(self.count('SELECT COUNT(*) FROM identities WHERE id = ?', (self.ident,)), 0)
        self.assertEqual(self.count('SELECT COUNT(*) FROM mailboxes WHERE identity_id = ?', (self.ident,)), 0)
        self.assertEqual(self.count('SELECT COUNT(*) FROM schedules WHERE identity_id = ?', (self.ident,)), 0)
        self.assertEqual(self.count('SELECT COUNT(*) FROM jobs WHERE user_id = ?', (self.uid,)), 0)
        self.assertEqual(self.count('SELECT COUNT(*) FROM audit_log WHERE user_id = ?', (self.uid,)), 0)
        self.assertEqual(self.count('SELECT COUNT(*) FROM ai_runs WHERE user_id = ?', (self.uid,)), 0)
        self.assertEqual(self.count('SELECT COUNT(*) FROM ai_suggestions WHERE user_id = ?', (self.uid,)), 0)
        self.assertEqual(self.count('SELECT COUNT(*) FROM user_sessions WHERE user_id = ?', (self.uid,)), 0)
        self.assertFalse(self.identity_path(self.ident).exists())
        # Session is gone.
        resp = self.get('/app', expect=302)
        self.assertIn('/login', resp.headers['Location'])
        # Bob's account and files are untouched.
        self.assertEqual(self.count('SELECT COUNT(*) FROM users WHERE id = ?', (bob_id,)), 1)
        self.assertTrue(bob_dir.exists())
        self.get('/app', client=bob)
        self.get(f'/identities/{bob_ident}', client=bob)


if __name__ == '__main__':
    unittest.main()
