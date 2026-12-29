import unittest

from tests.support import ALICE_EMAIL, AppTestCase

from openincogni import mailbox


def valid_form(**overrides):
    data = {
        'email': 'person@example.com',
        'smtp_host': 'smtp.example.com', 'smtp_port': '587', 'smtp_security': 'starttls', 'smtp_user': '',
        'imap_host': 'imap.example.com', 'imap_port': '993', 'imap_security': 'ssl', 'imap_user': '',
        'smtp_password': 'app-password-1', 'imap_password': '',
    }
    data.update(overrides)
    return data


class ProviderDefaultsTests(unittest.TestCase):
    def test_known_providers(self):
        gmail = mailbox.provider_defaults('Alice@Gmail.com')
        self.assertEqual(gmail, {'smtp_host': 'smtp.gmail.com', 'smtp_port': 587, 'smtp_security': 'starttls',
                                 'imap_host': 'imap.gmail.com', 'imap_port': 993, 'imap_security': 'ssl'})
        yahoo = mailbox.provider_defaults('person@yahoo.com')
        self.assertEqual(yahoo['smtp_port'], 465)
        self.assertEqual(yahoo['smtp_security'], 'ssl')
        self.assertEqual(yahoo['imap_host'], 'imap.mail.yahoo.com')
        fastmail = mailbox.provider_defaults('person@fastmail.com')
        self.assertEqual(fastmail['smtp_host'], 'smtp.fastmail.com')
        self.assertEqual(fastmail['smtp_security'], 'ssl')
        outlook = mailbox.provider_defaults('person@outlook.com')
        self.assertEqual(outlook['smtp_host'], 'smtp-mail.outlook.com')
        self.assertEqual(outlook['imap_host'], 'outlook.office365.com')

    def test_unknown_provider_gets_blank_hosts_and_safe_ports(self):
        got = mailbox.provider_defaults('person@small-company.example')
        self.assertEqual(got['smtp_host'], '')
        self.assertEqual(got['imap_host'], '')
        self.assertEqual(got['smtp_port'], 587)
        self.assertEqual(got['imap_port'], 993)
        self.assertEqual(got['smtp_security'], 'starttls')
        self.assertEqual(got['imap_security'], 'ssl')
        self.assertEqual(mailbox.provider_defaults(''), mailbox.provider_defaults('person@small-company.example'))


class ValidateMailboxTests(unittest.TestCase):
    def test_clean_valid_form(self):
        clean = mailbox.validate_mailbox(valid_form())
        self.assertEqual(clean['email'], 'person@example.com')
        self.assertEqual(clean['smtp_user'], 'person@example.com')  # defaults to the mailbox address
        self.assertEqual(clean['imap_user'], 'person@example.com')
        self.assertEqual(clean['smtp_port'], 587)
        self.assertEqual(clean['imap_port'], 993)
        self.assertEqual(clean['smtp_password'], 'app-password-1')
        self.assertEqual(clean['imap_password'], '')

    def test_host_normalisation(self):
        clean = mailbox.validate_mailbox(valid_form(smtp_host='https://SMTP.Example.com:587/some/path',
                                                    imap_host='[imap.example.com]'))
        self.assertEqual(clean['smtp_host'], 'smtp.example.com')
        self.assertEqual(clean['imap_host'], 'imap.example.com')

    def test_host_errors(self):
        for value in ('', '   ', 'not a host', '-bad.example', 'bad-.example', 'bad..example', 'http://', 'a' * 260):
            with self.assertRaises(ValueError, msg=repr(value)):
                mailbox.validate_mailbox(valid_form(smtp_host=value))
            with self.assertRaises(ValueError, msg=repr(value)):
                mailbox.validate_mailbox(valid_form(imap_host=value))

    def test_port_errors(self):
        for field in ('smtp_port', 'imap_port'):
            for value in ('', 'abc', '0', '-1', '65536', '12.5', None):
                with self.assertRaises(ValueError, msg=(field, value)):
                    mailbox.validate_mailbox(valid_form(**{field: value}))

    def test_security_errors(self):
        for field in ('smtp_security', 'imap_security'):
            for value in ('', 'none', 'tls', 'plain', None):
                with self.assertRaises(ValueError, msg=(field, value)):
                    mailbox.validate_mailbox(valid_form(**{field: value}))

    def test_usernames(self):
        with self.assertRaises(ValueError):
            mailbox.validate_mailbox(valid_form(email='', smtp_user='', imap_user=''))
        with self.assertRaises(ValueError):
            mailbox.validate_mailbox(valid_form(email='', smtp_user='', imap_user='imap-user'))
        with self.assertRaises(ValueError):
            mailbox.validate_mailbox(valid_form(smtp_user='bad\nuser'))
        clean = mailbox.validate_mailbox(valid_form(email='', smtp_user='smtp-user', imap_user='imap-user'))
        self.assertEqual((clean['smtp_user'], clean['imap_user']), ('smtp-user', 'imap-user'))

    def test_password_rules(self):
        with self.assertRaises(ValueError):
            mailbox.validate_mailbox(valid_form(smtp_password=''))
        # An existing saved mailbox may be updated without re-entering the password.
        clean = mailbox.validate_mailbox(valid_form(smtp_password=''), existing={'identity_id': 'x'})
        self.assertEqual(clean['smtp_password'], '')
        with self.assertRaises(ValueError):
            mailbox.validate_mailbox(valid_form(smtp_password='x' * 1001))
        with self.assertRaises(ValueError):
            mailbox.validate_mailbox(valid_form(imap_password='x' * 1001))


class SavedMailboxTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.ident = self.make_identity(self.uid, email='jane@example.com', label='Jane')
        self.box = self.app.extensions['openincogni']['secret_box']

    def save(self, **overrides):
        data = valid_form(email='jane@example.com', **overrides)
        return mailbox.save_mailbox(self.conn, self.box, self.ident, 'jane@example.com', data)

    def test_save_encrypts_and_falls_back_imap_password(self):
        row = self.save()
        self.assertEqual(row['identity_id'], self.ident)
        self.assertEqual(row['email'], 'jane@example.com')
        raw = self.conn.execute('SELECT * FROM mailboxes WHERE identity_id = ?', (self.ident,)).fetchone()
        self.assertNotIn('app-password-1', raw['password_enc'])
        self.assertIsNone(raw['imap_password_enc'], 'shared IMAP password must not be stored as a separate secret')
        self.assertEqual(self.box.decrypt(raw['password_enc']), 'app-password-1')
        self.assertEqual(mailbox.passwords(dict(raw), self.box), ('app-password-1', 'app-password-1'))
        meta = mailbox.mailbox_meta(mailbox.get_mailbox(self.conn, self.ident))
        self.assertEqual(set(meta), {'email', 'smtp_host', 'smtp_port', 'smtp_security', 'smtp_user',
                                     'imap_host', 'imap_port', 'imap_security', 'imap_user'})
        self.assertNotIn('password', repr(meta).lower())

    def test_update_without_password_keeps_old_one(self):
        self.save()
        row = self.save(smtp_host='smtp.new.example', smtp_port='2525', smtp_password='')
        self.assertEqual(row['smtp_host'], 'smtp.new.example')
        self.assertEqual(row['smtp_port'], 2525)
        self.assertEqual(mailbox.passwords(mailbox.get_mailbox(self.conn, self.ident), self.box),
                         ('app-password-1', 'app-password-1'))

    def test_separate_imap_password_and_update(self):
        self.save(imap_password='imap-secret-2')
        raw = self.conn.execute('SELECT password_enc, imap_password_enc FROM mailboxes WHERE identity_id = ?',
                                (self.ident,)).fetchone()
        self.assertIsNotNone(raw['imap_password_enc'])
        self.assertNotIn('imap-secret-2', raw['imap_password_enc'])
        self.assertEqual(self.box.decrypt(raw['imap_password_enc']), 'imap-secret-2')
        self.assertEqual(mailbox.passwords(mailbox.get_mailbox(self.conn, self.ident), self.box),
                         ('app-password-1', 'imap-secret-2'))
        # Changing only the SMTP password keeps the distinct IMAP password.
        self.save(smtp_password='smtp-secret-3', imap_password='')
        self.assertEqual(mailbox.passwords(mailbox.get_mailbox(self.conn, self.ident), self.box),
                         ('smtp-secret-3', 'imap-secret-2'))
        # Changing only the IMAP password keeps SMTP.
        self.save(smtp_password='', imap_password='imap-secret-4')
        self.assertEqual(mailbox.passwords(mailbox.get_mailbox(self.conn, self.ident), self.box),
                         ('smtp-secret-3', 'imap-secret-4'))
        # A new SMTP password on a mailbox that never had a separate IMAP one updates both.
        other = self.make_identity(self.uid, email='second@example.com', label='Second')
        mailbox.save_mailbox(self.conn, self.box, other, 'second@example.com',
                             valid_form(email='second@example.com', smtp_password='first-secret'))
        mailbox.save_mailbox(self.conn, self.box, other, 'second@example.com',
                             valid_form(email='second@example.com', smtp_password='second-secret'))
        self.assertEqual(mailbox.passwords(mailbox.get_mailbox(self.conn, other), self.box),
                         ('second-secret', 'second-secret'))

    def test_invalid_update_leaves_saved_row(self):
        self.save()
        with self.assertRaises(ValueError):
            self.save(smtp_host='bad host')
        row = mailbox.get_mailbox(self.conn, self.ident)
        self.assertEqual(row['smtp_host'], 'smtp.example.com')
        self.assertEqual(mailbox.passwords(row, self.box), ('app-password-1', 'app-password-1'))

    def test_delete_and_missing(self):
        self.assertIsNone(mailbox.get_mailbox(self.conn, self.ident))
        self.assertIsNone(mailbox.mailbox_meta(None))
        self.assertEqual(mailbox.passwords(None, self.box), (None, None))
        self.save()
        self.assertIsNotNone(mailbox.get_mailbox(self.conn, self.ident))
        mailbox.delete_mailbox(self.conn, self.ident)
        self.assertIsNone(mailbox.get_mailbox(self.conn, self.ident))

    def test_connection_to_closed_port_reports_both_failures(self):
        meta = {'email': 'jane@example.com', 'smtp_host': '127.0.0.1', 'smtp_port': 9, 'smtp_security': 'starttls',
                'smtp_user': 'jane@example.com', 'imap_host': '127.0.0.1', 'imap_port': 9, 'imap_security': 'ssl',
                'imap_user': 'jane@example.com'}
        result = mailbox.test_connection(meta, 'secret', 'secret', timeout=1)
        self.assertFalse(result['smtp']['ok'])
        self.assertTrue(result['smtp']['message'])
        self.assertFalse(result['imap']['ok'])
        self.assertTrue(result['imap']['message'])


if __name__ == '__main__':
    unittest.main()
