import concurrent.futures
import json
import os
import re
import stat
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.support import ALICE_EMAIL, AppTestCase

from openincogni import engine_ctx, mailbox, services
from openincogni.security import SecretBox
from openincogni.vendor.fuck_data_brokers import storage, tracker

REF_RE = re.compile(r'^req-[0-9a-f]{8}$')


class EngineOpsTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.ident = self.make_identity(self.uid, email='jane@example.com', label='Jane')
        self.box = self.app.extensions['openincogni']['secret_box']
        self._ctx = self.app.app_context()
        self._ctx.push()
        self.addCleanup(self._ctx.pop)

    def jane(self, **overrides):
        data = self.identity_form()
        data.update({'name': 'Jane Doe', 'email': 'jane@example.com'})
        data.update(overrides)
        return data

    # --- identity / profile ---------------------------------------------------------------

    def test_create_identity_loads_bundled_brokers_and_default_schedules(self):
        state = self.read_state(self.ident)
        self.assertEqual(state['profile']['email'], 'jane@example.com')
        self.assertEqual(state['profile']['place'], 'texas')
        self.assertGreaterEqual(len(state['brokers']), 500)
        self.assertEqual(len(state['requests']), 0)
        row = self.conn.execute('SELECT * FROM identities WHERE id = ?', (self.ident,)).fetchone()
        self.assertEqual(row['label'], 'Jane')
        self.assertEqual(row['user_id'], self.uid)
        # Private per-identity folder.
        mode = stat.S_IMODE(os.stat(self.identity_path(self.ident)).st_mode)
        self.assertEqual(mode & 0o077, 0, oct(mode))
        schedules = self.conn.execute('SELECT name, kind, cron FROM schedules WHERE identity_id = ? ORDER BY id',
                                      (self.ident,)).fetchall()
        self.assertEqual([(s['name'], s['kind'], s['cron']) for s in schedules],
                         [('Daily routine', 'routine', '0 9 * * *'), ('Read replies', 'sync_inbox', '0 */6 * * *')])
        self.assertTrue(engine_ctx.valid_identity_id(self.ident))
        self.assertIsNone(storage.HOME_OVERRIDE.get())

    def test_create_identity_validation_cleans_up(self):
        with self.assertRaises(Exception) as caught:
            services.create_identity(self.conn, self.uid, self.jane(email='not-an-email', label='Broken'))
        self.assertTrue(str(caught.exception))
        self.assertFalse(self.conn.execute("SELECT 1 FROM identities WHERE label = 'Broken'").fetchone())
        with self.assertRaises(services.ServiceError):
            services.create_identity(self.conn, self.uid, self.jane(label='   '))

    def test_profile_update_rewrites_unsent_letter(self):
        made = services.op_prepare_letters(self.ident, limit=1)
        self.assertEqual(made['written'], 1)
        ref = made['letters'][0]['ref']
        self.assertRegex(ref, REF_RE)
        old = self.read_state(self.ident)['requests'][ref]
        self.assertIn('Jane Doe', old['subject'] + old['body'])

        result = services.op_set_profile(self.ident, self.jane(name='Jane Q. Doe'))
        self.assertEqual(result['profile']['name'], 'Jane Q. Doe')
        self.assertEqual(len(result['redrafted']), 1)
        after = self.read_state(self.ident)['requests'][ref]
        self.assertIn('Jane Q. Doe', after['subject'] + after['body'])
        self.assertNotIn('Jane Doe', after['subject'] + after['body'])
        self.assertEqual(after['state'], 'draft')

    def test_profile_validation_rejects_bad_email(self):
        with self.assertRaises(Exception):
            services.op_set_profile(self.ident, self.jane(email='nope'))

    # --- letters, sending, replies ------------------------------------------------------

    def test_prepare_letters_and_mark_sent(self):
        made = services.op_prepare_letters(self.ident, limit=3)
        self.assertEqual(made['written'], 3)
        refs = [item['ref'] for item in made['letters']]
        self.assertEqual(len(set(refs)), 3)
        state = self.read_state(self.ident)
        for ref in refs:
            request = state['requests'][ref]
            self.assertEqual(request['state'], 'draft')
            self.assertEqual(request['sent_at'], 0)
        self.assertEqual(services.op_prepare_letters(self.ident, limit=3, match='zzz-no-such-broker')['written'], 0)

        done = services.op_mark_sent(self.ident, [refs[0]])
        self.assertEqual(done, [refs[0]])
        state = self.read_state(self.ident)
        self.assertEqual(state['requests'][refs[0]]['state'], 'sent')
        self.assertGreater(state['requests'][refs[0]]['sent_at'], 0)
        # Marking the same reference again does nothing and reports it.
        with self.assertRaises(services.ServiceError):
            services.op_mark_sent(self.ident, [refs[0]])
        with self.assertRaises(services.ServiceError):
            services.op_mark_sent(self.ident, ['garbage'])
        with self.assertRaises(services.ServiceError):
            services.op_mark_sent(self.ident, [])
        # Unknown but well-formed reference is rejected by the engine.
        with self.assertRaises(Exception):
            services.op_mark_sent(self.ident, ['req-deadbeef'])
        # Limits are validated.
        with self.assertRaises(services.ServiceError):
            services.op_prepare_letters(self.ident, limit=0)
        with self.assertRaises(services.ServiceError):
            services.op_prepare_letters(self.ident, limit='abc')

    def test_their_ref(self):
        ref = services.op_prepare_letters(self.ident, limit=1)['letters'][0]['ref']
        result = services.op_set_their_ref(self.ident, ref, '  CASE-12345  ')
        self.assertEqual(result, {'ref': ref, 'their_ref': 'CASE-12345'})
        self.assertEqual(self.read_state(self.ident)['requests'][ref]['their_ref'], 'CASE-12345')
        for bad_ref, bad_number in ((ref, ''), (ref, '   '), (ref, 'x' * 100), (ref, 'bad\x01ref'), ('nope', 'A1'),
                                    ('req-deadbeef', 'A1')):
            with self.assertRaises(services.ServiceError, msg=(bad_ref, bad_number)):
                services.op_set_their_ref(self.ident, bad_ref, bad_number)

    def test_read_reply_marks_draft_sent_and_records_result(self):
        ref = services.op_prepare_letters(self.ident, limit=1)['letters'][0]['ref']
        result = services.op_read_reply(
            self.ident, ref,
            'Thank you for contacting us. We have received your request and will process it. Your reference is CASE-99887.')
        self.assertEqual(result['ref'], ref)
        self.assertEqual(result['kind'], 'received')
        state = self.read_state(self.ident)
        self.assertGreater(state['requests'][ref]['sent_at'], 0)
        self.assertEqual(state['requests'][ref]['their_ref'], 'CASE-99887')

        with self.assertRaises(services.ServiceError):
            services.op_read_reply(self.ident, ref, '   ')
        with self.assertRaises(services.ServiceError):
            services.op_read_reply(self.ident, 'not-a-ref', 'We received it.')
        with self.assertRaises(Exception):
            services.op_read_reply(self.ident, 'req-deadbeef', 'We received it.')

    def test_read_reply_without_reference_finds_it_in_text(self):
        ref = services.op_prepare_letters(self.ident, limit=1)['letters'][0]['ref']
        services.op_mark_sent(self.ident, [ref])
        result = services.op_read_reply(
            self.ident, None, f'Re: your request [{ref}]. We have deleted the data we held about you.')
        self.assertEqual(result['ref'], ref)
        self.assertIn(result['kind'], ('done', 'no_record'))

    def test_teach_rule_and_re_read(self):
        first = services.op_prepare_letters(self.ident, limit=2)['letters']
        ref, ref2 = first[0]['ref'], first[1]['ref']
        unclear_text = 'A follow-up note: our archivist reviewed the file on Tuesday.'
        result = services.op_read_reply(self.ident, ref, unclear_text)
        self.assertEqual(result['kind'], 'unclear')

        # Clearly invalid rules are rejected by the engine.
        with self.assertRaises(Exception):
            services.op_teach(self.ident, 'done', 'the')
        with self.assertRaises(Exception):
            services.op_teach(self.ident, 'not_a_kind', 'archivist reviewed the file')

        # op_teach_and_reread validates that the phrase really changes the classification.
        with self.assertRaises(services.ServiceError):
            services.op_teach_and_reread(self.ident, ref2, unclear_text, 'done', 'completely absent phrase')

        # A good rule makes the engine read the same reply differently.
        taught = services.op_teach(self.ident, 'done', 'archivist reviewed the file')
        self.assertGreaterEqual(taught['rules_you_taught'], 1)
        state = self.read_state(self.ident)
        self.assertIn(['done', 'archivist reviewed the file'], state['learned'])

        done = services.op_teach_and_reread(self.ident, ref2, unclear_text, 'done', 'reviewed the file on tuesday')
        self.assertEqual(done['kind'], 'done')
        state = self.read_state(self.ident)
        self.assertEqual(state['requests'][ref2]['state'], 'done')
        self.assertIn(['done', 'reviewed the file on tuesday'], state['learned'])
        with self.assertRaises(services.ServiceError):
            services.op_teach_and_reread(self.ident, 'req-deadbeef', unclear_text, 'done', 'archivist reviewed the file')

    def test_set_aside_first_letter_skips_broker(self):
        made = services.op_prepare_letters(self.ident, limit=1)
        ref = made['letters'][0]['ref']
        broker_key = made['letters'][0]['broker_key']
        outcome = services.op_set_aside(self.ident, ref, 'request')
        self.assertTrue(outcome['brokers'] or outcome['set_aside'])
        state = self.read_state(self.ident)
        self.assertNotIn(ref, state['requests'])
        self.assertIn(broker_key, state.get('skip', []))
        with self.assertRaises(services.ServiceError):
            services.op_set_aside(self.ident, 'bad-ref')

    def test_apply_queued_text(self):
        made = services.op_prepare_letters(self.ident, limit=1)
        ref = made['letters'][0]['ref']
        with self.assertRaises(services.ServiceError):
            services.op_apply_queued_text(self.ident, ref, 'request', 'No reference here', 'Body text.')
        with self.assertRaises(services.ServiceError):
            services.op_apply_queued_text(self.ident, ref, 'request', 'Subject ' + ref, '   ')
        result = services.op_apply_queued_text(self.ident, ref, 'request', 'Updated subject [' + ref + ']',
                                               'Updated polite body mentioning ' + ref + '.')
        self.assertEqual(result['subject'], 'Updated subject [' + ref + ']')
        state = self.read_state(self.ident)
        self.assertEqual(state['requests'][ref]['body'], 'Updated polite body mentioning ' + ref + '.')
        self.assertEqual(state['requests'][ref]['subject'], 'Updated subject [' + ref + ']')
        with self.assertRaises(services.ServiceError):
            services.op_apply_queued_text(self.ident, 'req-deadbeef', 'request', 'S req-deadbeef', 'B')
        # Once sent, the first letter can no longer be rewritten.
        services.op_mark_sent(self.ident, [ref])
        with self.assertRaises(services.ServiceError):
            services.op_apply_queued_text(self.ident, ref, 'request', 'Late [' + ref + ']', 'Late body.')

    # --- broker list ---------------------------------------------------------------------

    def test_add_skip_restore_fix_and_undo(self):
        name = services.op_add_broker(self.ident, 'Acme Data Co', 'privacy@acme-data.example', 'https://acme-data.example')
        key = name
        self.assertTrue(key.startswith('me-'), key)
        state = self.read_state(self.ident)
        self.assertEqual(state['brokers'][key]['name'], 'Acme Data Co')
        self.assertEqual(state['brokers'][key]['email'], 'privacy@acme-data.example')

        skipped = services.op_skip(self.ident, 'Acme Data Co')
        self.assertTrue(skipped['skipped_now'])
        self.assertIn('Acme Data Co', skipped['brokers'])
        self.assertIn(key, self.read_state(self.ident).get('skip', []))
        # Writing a letter for a skipped broker is refused with a reason.
        result = services.op_prepare_for_broker(self.ident, key)
        self.assertEqual(result['written'], 0)
        self.assertIn('skipped', result['reason'].lower())
        restored = services.op_skip(self.ident, 'Acme Data Co', undo=True)
        self.assertFalse(restored['skipped_now'])
        self.assertNotIn(key, self.read_state(self.ident).get('skip', []))

        fixed = services.op_fix(self.ident, 'Acme Data Co', 'dpo@acme-data.example', None)
        self.assertEqual(fixed['broker'], 'Acme Data Co')
        self.assertEqual(self.read_state(self.ident)['brokers'][key]['email'], 'dpo@acme-data.example')
        undone = services.op_fix(self.ident, 'Acme Data Co', None, None, undo=True)
        self.assertEqual(undone['fixed'], {})
        self.assertNotIn(key, self.read_state(self.ident).get('fixed', {}))

        with self.assertRaises(Exception):
            services.op_add_broker(self.ident, '', 'x@example.com')

    def test_prepare_for_unknown_broker_is_refused(self):
        with self.assertRaises(services.ServiceError):
            services.op_prepare_for_broker(self.ident, 'no-such-key')

    def test_prepare_for_broker_and_duplicate_guard(self):
        state = self.read_state(self.ident)
        key = next(k for k, b in state['brokers'].items()
                   if b.get('email') and not b.get('left_out') and not k.startswith(('tel-', 'app-')))
        first = services.op_prepare_for_broker(self.ident, key)
        self.assertEqual(first['written'], 1)
        self.assertRegex(first['items'][0]['ref'], REF_RE)
        # Ask for a second letter for the same broker: nothing is written and a reason is given.
        second = services.op_prepare_for_broker(self.ident, key)
        self.assertEqual(second['written'], 0)
        self.assertIn('already has a request', second['reason'])

    def test_broker_rows_filters(self):
        state = self.read_state(self.ident)
        all_rows = services.broker_rows(state)
        self.assertGreater(all_rows['total'], 500)
        self.assertEqual(len(all_rows['rows']), 25)
        self.assertGreater(all_rows['pages'], 1)
        first = services.broker_rows(state, q='Acme', kind='')
        self.assertEqual(first['total'], 0)
        some = services.broker_rows(state, status='ready')
        self.assertGreater(some['total'], 0)
        self.assertTrue(all(row['status_key'] == 'ready' for row in some['rows']))
        empty = services.broker_rows(state, q='zzz-no-such-broker-anywhere')
        self.assertEqual(empty['total'], 0)

    # --- forms ---------------------------------------------------------------------------

    def _form_broker_key(self):
        state = self.read_state(self.ident)
        for key, broker in state['brokers'].items():
            if (not broker.get('email') and broker.get('rights_url') and not broker.get('left_out')
                    and not broker.get('business') and not key.startswith(('tel-', 'app-'))):
                return key
        self.skipTest('no form-only broker available')

    def test_form_sheet_actions(self):
        key = self._form_broker_key()
        made = services.op_prepare_for_broker(self.ident, key, form=True)
        self.assertEqual(made['written'], 1)
        ref = made['items'][0]['ref']
        self.assertRegex(ref, REF_RE)
        request = self.read_state(self.ident)['requests'][ref]
        self.assertEqual(request['state'], 'draft')
        self.assertEqual(request.get('via'), 'form')
        # A form-only broker cannot be sent an email letter.
        email_attempt = services.op_prepare_for_broker(self.ident, key, form=False)
        self.assertEqual(email_attempt['written'], 0)

        # Demanding ID converts the request to an id_wall with a complaint route.
        outcome = services.op_form_demands_id(self.ident, ref)
        self.assertTrue(outcome.get('meaning'))
        self.assertEqual(self.read_state(self.ident)['requests'][ref]['state'], 'id_wall')

    def test_form_problem_check_and_submitted(self):
        # First form: record a broken form.
        key = self._form_broker_key()
        ref = services.op_prepare_for_broker(self.ident, key, form=True)['items'][0]['ref']
        outcome = services.op_form_problem(self.ident, ref, 'broken')
        self.assertTrue(isinstance(outcome, dict))
        # Checking an arbitrary third-party URL must be rejected by the engine.
        with self.assertRaises(Exception) as caught:
            services.op_check_form(self.ident, ref, 'https://evil.example/collect')
        self.assertTrue(str(caught.exception))

        # A fresh form sheet can be marked submitted.
        state = self.read_state(self.ident)
        other_key = None
        for k, b in state['brokers'].items():
            if (k != key and not b.get('email') and b.get('rights_url') and not b.get('left_out')
                    and not b.get('business') and not k.startswith(('tel-', 'app-'))):
                other_key = k
                break
        if other_key is None:
            self.skipTest('need a second form-only broker')
        ref2 = services.op_prepare_for_broker(self.ident, other_key, form=True)['items'][0]['ref']
        done = services.op_mark_sent(self.ident, [ref2])
        self.assertEqual(done, [ref2])
        request = self.read_state(self.ident)['requests'][ref2]
        self.assertEqual(request['state'], 'sent')
        self.assertGreater(request['sent_at'], 0)
        self.assertEqual(services.waiting_forms(self.read_state(self.ident)), [])

    # --- language and flags --------------------------------------------------------------

    def test_language_rules_follow_jurisdiction(self):
        # German first letters are not offered for a Texas profile.
        with self.assertRaises(services.ServiceError):
            services.op_set_language(self.ident, 'de')
        self.assertEqual(self.read_state(self.ident)['profile'].get('language'), None)
        self.assertEqual(services.op_set_language(self.ident, 'fr'), [])  # anything but 'de' means English

        # An EU profile may switch to German; unsent letters to German-language brokers are rewritten.
        eu = self.make_identity(self.uid, email='jane.eu@example.com', label='Jane EU', city='Berlin',
                                region='Berlin', country='Germany', place='eu')
        state = self.read_state(eu)
        german_key = next((key for key, broker in state['brokers'].items()
                           if broker.get('language') == 'de' and broker.get('email') and not broker.get('left_out')
                           and not broker.get('business') and not key.startswith(('tel-', 'app-'))), None)
        if german_key is None:
            self.skipTest('no German-language broker in the bundled snapshot')
        if services.op_prepare_for_broker(eu, german_key)['written'] != 1:
            self.skipTest('German-language broker not available for an EU profile')
        ref = services.op_prepare_letters(eu, limit=1)
        state = self.read_state(eu)
        ref = next(r for r, req in state['requests'].items() if req['broker'] == german_key)
        before = state['requests'][ref]['body']
        rewritten = services.op_set_language(eu, 'de')
        self.assertEqual(rewritten, [ref])
        state = self.read_state(eu)
        self.assertEqual(state['profile']['language'], 'de')
        after = state['requests'][ref]['body']
        self.assertNotEqual(before, after)
        # An English-language broker's letter stays English when the profile switches.
        english_key = next(key for key, broker in state['brokers'].items()
                           if broker.get('email') and not broker.get('left_out') and not broker.get('business')
                           and broker.get('language') != 'de' and not key.startswith(('tel-', 'app-')))
        services.op_prepare_for_broker(eu, english_key)
        self.assertEqual(services.op_set_language(eu, ''), [ref])
        final = self.read_state(eu)
        self.assertNotIn('language', final['profile'])
        self.assertEqual(final['requests'][ref]['body'], before)

    def test_flags_do_not_break(self):
        before = self.read_state(self.ident)
        services.op_set_flag(self.ident, 'business', True)
        self.assertTrue(self.read_state(self.ident).get('business'))
        services.op_set_flag(self.ident, 'registered', True)
        self.assertTrue(self.read_state(self.ident).get('registered'))
        services.op_set_flag(self.ident, 'apps', True)
        state = self.read_state(self.ident)
        self.assertTrue(state.get('avoid_apps') or state.get('no_apps') or state != before)
        with self.assertRaises(services.ServiceError):
            services.op_set_flag(self.ident, 'unknown-flag', True)

    def test_update_identity_automation_validation(self):
        services.update_identity_automation(self.conn, self.ident, {'ai_mode': 'auto', 'daily_send_limit': 5,
                                                                    'paused': True, 'auto_send': True})
        row = self.conn.execute('SELECT * FROM identities WHERE id = ?', (self.ident,)).fetchone()
        self.assertEqual(row['ai_mode'], 'auto')
        self.assertEqual(row['daily_send_limit'], 5)
        self.assertEqual(row['paused'], 1)
        self.assertEqual(row['auto_send'], 1)
        for bad in ({'ai_mode': 'yolo'}, {'daily_send_limit': 0}, {'daily_send_limit': 500}, {'daily_send_limit': 'x'}):
            with self.assertRaises(services.ServiceError):
                services.update_identity_automation(self.conn, self.ident, bad)


class SendingTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.ident = self.make_identity(self.uid, email='jane@example.com', label='Jane')
        self.box = self.app.extensions['openincogni']['secret_box']
        self._ctx = self.app.app_context()
        self._ctx.push()
        self.addCleanup(self._ctx.pop)

    def _mailbox(self):
        mailbox.save_mailbox(self.conn, self.box, self.ident, 'jane@example.com', {
            'smtp_host': 'smtp.example.com', 'smtp_port': 587, 'smtp_security': 'starttls', 'smtp_user': 'jane@example.com',
            'smtp_password': 'smtp-secret-password', 'imap_host': 'imap.example.com', 'imap_port': 993,
            'imap_security': 'ssl', 'imap_user': 'jane@example.com', 'imap_password': '',
        })
        engine_ctx.write_mail_json(self.ident, mailbox.mailbox_meta(mailbox.get_mailbox(self.conn, self.ident)))

    def test_send_without_mailbox_is_a_clear_error(self):
        services.op_prepare_letters(self.ident, limit=1)
        with self.assertRaises(services.ServiceError) as caught:
            services.op_send(self.ident, self.conn, self.box, limit=5, accept_warning=True)
        self.assertIn('mailbox', str(caught.exception).lower())

    def test_first_use_warning_holds_new_letters(self):
        self._mailbox()
        refs = [item['ref'] for item in services.op_prepare_letters(self.ident, limit=2)['letters']]
        with mock.patch.object(tracker, 'send_all') as send_all:
            outcome = services.op_send(self.ident, self.conn, self.box, limit=5, accept_warning=False)
        send_all.assert_not_called()
        self.assertEqual(outcome['sent'], [])
        self.assertTrue(outcome['held_new'])
        self.assertIn('Nothing was sent', outcome['note'])
        self.assertEqual(outcome['bounced'], [])
        state = self.read_state(self.ident)
        self.assertFalse(state.get('letters_warning_accepted'))
        for ref in refs:
            self.assertEqual(state['requests'][ref]['state'], 'draft')
        # followups_only ignores first letters: with only first-letter drafts queued there is nothing to send.
        with mock.patch.object(tracker, 'send_all') as send_all:
            outcome = services.op_send_followups(self.ident, self.conn, self.box, limit=5)
        send_all.assert_not_called()
        self.assertFalse(outcome['held_new'])
        self.assertIn('no email is waiting', outcome['note'])

    def test_accept_warning_sends_with_password_from_db(self):
        self._mailbox()
        refs = [item['ref'] for item in services.op_prepare_letters(self.ident, limit=2)['letters']]

        def fake_send_all(state, limit, *, password, first_letters=True, scheduled=False):
            self.assertEqual(password, 'smtp-secret-password')
            self.assertEqual(limit, 5)
            self.assertTrue(first_letters)
            self.assertFalse(scheduled)
            return [refs[0], refs[1] + ' (refused: 550 no)', 'req-00000000 (bounced: mailbox full)']

        with mock.patch.object(tracker, 'send_all', side_effect=fake_send_all) as send_all:
            outcome = services.op_send(self.ident, self.conn, self.box, limit=5, accept_warning=True)
        self.assertEqual(send_all.call_count, 1)
        self.assertEqual(outcome['sent'], [refs[0]])
        self.assertEqual(outcome['refused'], [refs[1] + ' (refused: 550 no)'])
        self.assertEqual(outcome['bounced'], ['req-00000000 (bounced: mailbox full)'])
        self.assertFalse(outcome['held_new'])
        state = self.read_state(self.ident)
        self.assertTrue(state.get('letters_warning_accepted'))
        # Audit rows drive today's counters and the daily limit.
        services.record_sent_audit(self.conn, self.ident, outcome['sent'], outcome['bounced'])
        self.assertEqual(services.sent_today(self.conn, self.ident), 2)  # one sent + one bounced first letter
        # Second send no longer needs the warning and sends the next batch.
        with mock.patch.object(tracker, 'send_all', return_value=[]) as send_all:
            services.op_send(self.ident, self.conn, self.box, limit=5, accept_warning=False)
        self.assertTrue(send_all.call_args.kwargs['first_letters'])

    def test_mail_json_written_privately_without_secrets(self):
        self._mailbox()
        data = self.mail_json(self.ident)
        self.assertEqual(data['email'], 'jane@example.com')
        self.assertEqual(data['SMTP']['server'], 'smtp.example.com:587')
        self.assertEqual(data['IMAP']['server'], 'imap.example.com:993')
        self.assertNotIn('smtp-secret-password', json.dumps(data))
        path = self.identity_path(self.ident) / 'mail.json'
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode) & 0o077, 0)

    def test_op_inbox_with_fake_inbound(self):
        self._mailbox()
        from openincogni.vendor.fuck_data_brokers import inbound

        with mock.patch.object(inbound, 'inbox', return_value=[]) as fake_inbox, \
                mock.patch.object(inbound, 'set_aside', return_value=None):
            outcome = services.op_inbox(self.ident, self.conn, self.box)
        self.assertEqual(outcome['replies'], [])
        self.assertEqual(outcome['captured'], [])
        fake_inbox.assert_called_once()
        self.assertEqual(fake_inbox.call_args.kwargs['password'], 'smtp-secret-password')


class ConcurrencyTests(AppTestCase):
    def test_identities_run_concurrently_without_crossing_homes(self):
        self.register()
        uid = self.user_id(ALICE_EMAIL)
        first = self.make_identity(uid, email='one@example.com', label='One')
        second = self.make_identity(uid, email='two@example.com', label='Two')
        barrier = threading.Barrier(2, timeout=20)
        errors: list[BaseException] = []

        def work(identity_id: str, name: str, email: str, worker: int):
            try:
                with self.app.app_context():
                    data = self.identity_form(name=name, email=email, label='X')
                    with engine_ctx.engine_home(engine_ctx.identity_dir(identity_id)):
                        for _ in range(4):
                            barrier.wait()
                            seen = storage.HOME_OVERRIDE.get()
                            assert str(seen).endswith(identity_id), (seen, identity_id)
                            services.op_set_profile(identity_id, data)
                            assert str(storage.HOME_OVERRIDE.get()).endswith(identity_id)
                            assert engine_ctx.read_state(identity_id)['profile']['name'] == name
                            services.op_prepare_letters(identity_id, limit=1)
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(work, first, 'Person One', 'one@example.com', 1),
                       pool.submit(work, second, 'Person Two', 'two@example.com', 2)]
            for future in futures:
                future.result()
        self.assertEqual(errors, [])
        state_one = self.read_state(first)
        state_two = self.read_state(second)
        self.assertEqual(state_one['profile']['name'], 'Person One')
        self.assertEqual(state_two['profile']['name'], 'Person Two')
        self.assertEqual(state_one['profile']['email'], 'one@example.com')
        self.assertEqual(state_two['profile']['email'], 'two@example.com')
        # Each identity only ever wrote letters into its own state file.
        refs_one = set(state_one['requests'])
        refs_two = set(state_two['requests'])
        self.assertTrue(refs_one)
        self.assertTrue(refs_two)
        self.assertFalse(refs_one & refs_two)
        for ref in refs_one:
            self.assertEqual(state_one['requests'][ref]['state'], 'draft')
        # The main thread's context is untouched.
        self.assertIsNone(storage.HOME_OVERRIDE.get())

    def test_identity_lock_serialises_read_modify_write(self):
        self.register()
        uid = self.user_id(ALICE_EMAIL)
        ident = self.make_identity(uid, email='lock@example.com', label='Lock')
        active = 0
        peak = 0
        guard = threading.Lock()

        def work():
            nonlocal active, peak
            with self.app.app_context():
                with engine_ctx.engine_transaction(ident) as state:
                    with guard:
                        active += 1
                        peak = max(peak, active)
                    time.sleep(0.02)
                    with guard:
                        active -= 1
                # engine_transaction uses an RLock; re-entering from the same thread is allowed.

        threads = [threading.Thread(target=work) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(peak, 1)
