import threading
import time
import unittest
from unittest import mock

from tests.support import ALICE_EMAIL, BOB_EMAIL, AppTestCase

from openincogni import cron, jobs, services


class JobQueueTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.ident = self.make_identity(self.uid, email='jane@example.com', label='Jane')
        # A second identity with its own default schedules, for ownership checks.
        self.ident2 = self.make_identity(self.uid, email='jane2@example.com', label='Jane Two')

    def enqueue(self, **overrides):
        data = dict(user_id=self.uid, identity_id=self.ident, kind='routine', payload={'limit': 1})
        data.update(overrides)
        return jobs.enqueue(self.conn, **data)

    def test_enqueue_dedupe_and_payload(self):
        first = self.enqueue(dedupe_key='manual:routine:x', max_attempts=5, backoff=120, payload={'limit': '7'})
        self.assertIsInstance(first, int)
        self.assertIsNone(self.enqueue(dedupe_key='manual:routine:x', payload={'limit': '8'}))
        job = jobs.get_job(self.conn, first)
        self.assertEqual(job['status'], 'queued')
        self.assertEqual(job['attempts'], 0)
        self.assertEqual(job['max_attempts'], 5)
        self.assertEqual(job['retry_backoff_seconds'], 120)
        self.assertEqual(job['payload'], {'limit': '7'})
        self.assertIsNone(job['result'])
        # Another user's job is invisible through the user-scoped getter.
        self.assertIsNone(jobs.get_job(self.conn, first, user_id=self.uid + 999))
        with self.assertRaises(services.ServiceError):
            self.enqueue(kind='not-a-kind')
        # Invalid limits are clamped at enqueue time.
        small = self.enqueue(max_attempts=0, backoff=0)
        row = jobs.get_job(self.conn, small)
        self.assertEqual((row['max_attempts'], row['retry_backoff_seconds']), (1, 1))
        # A future run_after is stored.
        later = self.enqueue(run_after=time.time() + 500)
        self.assertGreater(jobs.get_job(self.conn, later)['run_after'], time.time() + 400)
        # The dedupe key stops blocking once the earlier job reaches a terminal state.
        self.assertTrue(jobs.cancel_job(self.conn, self.uid, first))
        again = self.enqueue(dedupe_key='manual:routine:x')
        self.assertIsInstance(again, int)
        # Cancelling or completing frees the key again.
        self.assertTrue(jobs.cancel_job(self.conn, self.uid, again))
        self.assertIsNotNone(self.enqueue(dedupe_key='manual:routine:x'))

    def test_list_jobs_filters_and_pagination(self):
        a = self.enqueue(kind='sync_inbox')
        b = self.enqueue(kind='chase', identity_id=self.ident2)
        c = self.enqueue(kind='chase')
        items, total = jobs.list_jobs(self.conn, self.uid)
        self.assertEqual(total, 3)
        self.assertEqual(len(items), 3)
        items, total = jobs.list_jobs(self.conn, self.uid, identity_id=self.ident)
        self.assertEqual((total, {i['id'] for i in items}), (2, {a, c}))
        items, total = jobs.list_jobs(self.conn, self.uid, kind='chase')
        self.assertEqual((total, {i['id'] for i in items}), (2, {b, c}))
        items, total = jobs.list_jobs(self.conn, self.uid, status='active')
        self.assertEqual(total, 3)
        items, total = jobs.list_jobs(self.conn, self.uid, status='succeeded')
        self.assertEqual((items, total), ([], 0))
        items, total = jobs.list_jobs(self.conn, self.uid, limit=1, offset=1)
        self.assertEqual((len(items), total), (1, 3))
        # The joined identity label and colour are available for display.
        self.assertEqual(items[0]['identity_label'] in ('Jane', 'Jane Two'), True)
        self.assertEqual(jobs.list_jobs(self.conn, self.uid + 999)[1], 0)
        self.assertEqual({j['id'] for j in jobs.active_jobs(self.conn, self.uid)}, {a, b, c})
        self.assertEqual({j['id'] for j in jobs.active_jobs(self.conn, self.uid, self.ident2)}, {b})

    def test_claim_complete_and_ownership(self):
        later = self.enqueue(run_after=time.time() + 500)
        self.assertIsNone(jobs.claim_next(self.conn))
        due = self.enqueue()
        claimed = jobs.claim_next(self.conn)
        self.assertEqual(claimed['id'], due)
        self.assertEqual(claimed['status'], 'running')
        self.assertEqual(claimed['attempts'], 1)
        self.assertEqual(claimed['payload'], {'limit': 1})
        self.assertIsNone(jobs.claim_next(self.conn))
        row = jobs.get_job(self.conn, due)
        self.assertEqual((row['status'], row['attempts']), ('running', 1))
        # A running job cannot be claimed again even if time advances; the future job still waits.
        self.assertIsNone(jobs.claim_next(self.conn))
        self.assertEqual(jobs.claim_next(self.conn, now=time.time() + 600)['id'], later)
        jobs.complete_job(self.conn, due, {'ok': True, 'count': 2})
        done = jobs.get_job(self.conn, due)
        self.assertEqual(done['status'], 'succeeded')
        self.assertEqual(done['result'], {'ok': True, 'count': 2})
        self.assertIsNotNone(done['finished_at'])
        self.assertIsNone(done['last_error'])
        self.assertFalse(jobs.cancel_job(self.conn, self.uid, due))
        self.assertFalse(jobs.retry_job(self.conn, self.uid, due))
        # A finished job can be put back in the queue with run-now.
        self.assertTrue(jobs.run_job_now(self.conn, self.uid, due))
        again = jobs.get_job(self.conn, due)
        self.assertEqual((again['status'], again['attempts'], again['result']), ('queued', 0, None))

    def test_failure_backoff_retries_and_max_attempts(self):
        job_id = self.enqueue(max_attempts=3, backoff=10)
        first = jobs.claim_next(self.conn)
        self.assertEqual(first['attempts'], 1)
        before = time.time()
        outcome = jobs.fail_job(self.conn, first, 'boom')
        self.assertEqual(outcome['status'], 'retrying')
        self.assertEqual(outcome['delay'], 10)
        self.assertGreaterEqual(outcome['run_after'], before + 9)
        row = jobs.get_job(self.conn, job_id)
        self.assertEqual((row['status'], row['last_error']), ('retrying', 'boom'))
        self.assertIsNone(jobs.claim_next(self.conn))
        second = jobs.claim_next(self.conn, now=outcome['run_after'] + 0.01)
        self.assertEqual((second['id'], second['attempts']), (job_id, 2))
        outcome = jobs.fail_job(self.conn, second, 'boom again', max_backoff=12)
        self.assertEqual((outcome['status'], outcome['delay']), ('retrying', 12))
        third = jobs.claim_next(self.conn, now=outcome['run_after'] + 0.01)
        self.assertEqual(third['attempts'], 3)
        outcome = jobs.fail_job(self.conn, third, 'last')
        self.assertEqual(outcome, {'status': 'failed', 'run_after': None})
        final = jobs.get_job(self.conn, job_id)
        self.assertEqual(final['status'], 'failed')
        self.assertEqual(final['last_error'], 'last')
        self.assertIsNotNone(final['finished_at'])
        self.assertIsNone(jobs.claim_next(self.conn, now=time.time() + 100000))

    def test_cancel_retry_and_run_now(self):
        job_id = self.enqueue(max_attempts=2, backoff=60)
        self.assertFalse(jobs.cancel_job(self.conn, self.uid + 999, job_id))
        self.assertFalse(jobs.cancel_job(self.conn, self.uid, 99999))
        self.assertTrue(jobs.run_job_now(self.conn, self.uid, job_id))
        self.assertTrue(jobs.cancel_job(self.conn, self.uid, job_id))
        row = jobs.get_job(self.conn, job_id)
        self.assertEqual(row['status'], 'cancelled')
        self.assertIsNotNone(row['finished_at'])
        self.assertFalse(jobs.cancel_job(self.conn, self.uid, job_id))
        self.assertTrue(jobs.retry_job(self.conn, self.uid, job_id))
        row = jobs.get_job(self.conn, job_id)
        self.assertEqual((row['status'], row['attempts'], row['last_error']), ('queued', 0, None))
        self.assertTrue(jobs.run_job_now(self.conn, self.uid, job_id))
        claimed = jobs.claim_next(self.conn)
        self.assertEqual(claimed['id'], job_id)
        self.assertFalse(jobs.cancel_job(self.conn, self.uid, job_id))
        self.assertFalse(jobs.retry_job(self.conn, self.uid, job_id))
        self.assertFalse(jobs.run_job_now(self.conn, self.uid, job_id))
        jobs.complete_job(self.conn, job_id, {'a': 1})
        self.assertFalse(jobs.retry_job(self.conn, self.uid, job_id))
        self.assertTrue(jobs.run_job_now(self.conn, self.uid, job_id))
        row = jobs.get_job(self.conn, job_id)
        self.assertEqual((row['status'], row['attempts'], row['result']), ('queued', 0, None))
        self.assertFalse(jobs.run_job_now(self.conn, self.uid + 999, job_id))
        self.assertFalse(jobs.retry_job(self.conn, self.uid + 999, job_id))
        self.assertFalse(jobs.run_job_now(self.conn, self.uid, 99999))

    def test_recover_stuck_jobs(self):
        retry_id = self.enqueue(max_attempts=2)
        fail_id = self.enqueue(max_attempts=1)
        self.conn.execute("UPDATE jobs SET status = 'running', attempts = 1 WHERE id = ?", (retry_id,))
        self.conn.execute("UPDATE jobs SET status = 'running', attempts = 1 WHERE id = ?", (fail_id,))
        queued = self.enqueue()
        before = time.time()
        count = jobs.recover_stuck_jobs(self.conn, now=before)
        self.assertEqual(count, 2)
        row = jobs.get_job(self.conn, retry_id)
        self.assertEqual(row['status'], 'retrying')
        self.assertEqual(row['run_after'], before)
        self.assertIn('restart', row['last_error'].lower())
        row = jobs.get_job(self.conn, fail_id)
        self.assertEqual(row['status'], 'failed')
        self.assertIn('restart', row['last_error'].lower())
        self.assertEqual(jobs.get_job(self.conn, queued)['status'], 'queued')


class ScheduleTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.ident = self.make_identity(self.uid, email='jane@example.com', label='Jane')
        self.ident2 = self.make_identity(self.uid, email='jane2@example.com', label='Jane Two')
        self.other_uid = self.uid + 500

    def create(self, **overrides):
        data = {'name': 'Morning run', 'kind': 'routine', 'cron': '0 9 * * *', 'timezone': 'UTC',
                'max_attempts': 4, 'retry_backoff_seconds': 120,
                'options': {'limit': '15', 'form_limit': '4', 'refresh': True, 'read': False, 'send': True,
                            'bogus': 'x', 'limit_extra': ''}}
        data.update(overrides)
        return jobs.create_schedule(self.conn, self.uid, self.ident, data)

    def test_default_schedules_created_with_identity(self):
        schedules = jobs.list_schedules(self.conn, self.uid, self.ident)
        self.assertEqual({s['kind'] for s in schedules}, {'routine', 'sync_inbox'})
        self.assertEqual({s['name'] for s in schedules}, {'Daily routine', 'Read replies'})
        routine = next(s for s in schedules if s['kind'] == 'routine')
        self.assertEqual(routine['cron'], '0 9 * * *')
        self.assertEqual(routine['options'], {'limit': 20, 'refresh': True, 'read': True, 'send': True})
        self.assertTrue(routine['description'])  # cron.describe() summary for the UI
        # A second call does not duplicate defaults.
        jobs.ensure_default_schedules(self.conn, self.uid, self.ident, 'UTC')
        self.assertEqual(len(jobs.list_schedules(self.conn, self.uid, self.ident)), 2)
        self.assertEqual(len(jobs.list_schedules(self.conn, self.uid, self.ident2)), 2)

    def test_create_validation_and_options(self):
        sid = self.create()
        sched = jobs.get_schedule(self.conn, sid, self.uid)
        self.assertEqual(sched['name'], 'Morning run')
        self.assertEqual(sched['kind'], 'routine')
        self.assertEqual(sched['cron'], '0 9 * * *')
        self.assertEqual(sched['timezone'], 'UTC')
        self.assertEqual(sched['max_attempts'], 4)
        self.assertEqual(sched['retry_backoff_seconds'], 120)
        self.assertEqual(sched['enabled'], 1)
        self.assertEqual(sched['options'], {'limit': '15', 'form_limit': '4', 'refresh': True, 'read': False, 'send': True})
        self.assertGreater(sched['next_run_at'], time.time())
        self.assertIsNone(jobs.get_schedule(self.conn, sid, self.other_uid))
        self.assertEqual(jobs.get_schedule(self.conn, sid)['id'], sid)
        disabled = self.create(enabled=False, name='  spaced   name  ', cron='*/5 * * * *')
        row = jobs.get_schedule(self.conn, disabled, self.uid)
        self.assertEqual((row['enabled'], row['name'], row['max_attempts'], row['retry_backoff_seconds']),
                         (0, 'spaced name', 4, 120))
        # Empty attempts/backoff fields fall back to the defaults.
        defaulted = self.create(name='Defaults', max_attempts='', retry_backoff_seconds='')
        row = jobs.get_schedule(self.conn, defaulted, self.uid)
        self.assertEqual((row['max_attempts'], row['retry_backoff_seconds']), (3, 300))
        for bad in (
            {'kind': 'bogus'},
            {'cron': 'not a cron'},
            {'cron': '0 9 * *'},
            {'timezone': 'Not/AZone'},
            {'max_attempts': 'abc'},
            {'max_attempts': 0},
            {'max_attempts': 99},
            {'retry_backoff_seconds': 'abc'},
            {'retry_backoff_seconds': 1},
            {'retry_backoff_seconds': 999999},
        ):
            with self.assertRaises(services.ServiceError, msg=bad):
                self.create(**bad)
        # Empty name falls back to the job kind label.
        unnamed = self.create(name='   ', kind='chase', options={'limit': '3'})
        row = jobs.get_schedule(self.conn, unnamed, self.uid)
        self.assertEqual(row['name'], 'Reminders and complaints')
        self.assertEqual(row['options'], {})  # chase takes no options

    def test_update_schedule_and_ownership(self):
        sid = self.create()
        old = jobs.get_schedule(self.conn, sid, self.uid)
        updated = jobs.update_schedule(self.conn, self.uid, sid, {
            'name': 'Evening run', 'cron': '30 18 * * 1-5', 'timezone': 'Europe/Berlin',
            'max_attempts': 6, 'retry_backoff_seconds': 600,
            'options': {'limit': 5, 'read': True, 'send': False, 'bogus': 1},
        })
        self.assertEqual(updated['name'], 'Evening run')
        self.assertEqual(updated['cron'], '30 18 * * 1-5')
        self.assertEqual(updated['timezone'], 'Europe/Berlin')
        self.assertEqual(updated['max_attempts'], 6)
        self.assertEqual(updated['retry_backoff_seconds'], 600)
        self.assertEqual(updated['options'], {'limit': 5, 'read': True, 'send': False})
        self.assertGreater(updated['next_run_at'], time.time())
        # Updating only the timezone recalculates the next run without touching the expression.
        only_tz = jobs.update_schedule(self.conn, self.uid, sid, {'timezone': 'America/New_York'})
        self.assertEqual((only_tz['timezone'], only_tz['cron']), ('America/New_York', '30 18 * * 1-5'))
        # Disable then re-enable: enabling refreshes next_run_at.
        self.conn.execute('UPDATE schedules SET next_run_at = 0 WHERE id = ?', (sid,))
        self.assertEqual(jobs.update_schedule(self.conn, self.uid, sid, {'enabled': False})['enabled'], 0)
        self.assertEqual(self.conn.execute('SELECT next_run_at FROM schedules WHERE id = ?', (sid,)).fetchone()[0], 0)
        enabled = jobs.update_schedule(self.conn, self.uid, sid, {'enabled': True})
        self.assertEqual(enabled['enabled'], 1)
        self.assertGreater(enabled['next_run_at'], time.time())
        # Bad values are rejected and leave the schedule intact.
        for bad in ({'cron': 'bad cron'}, {'timezone': 'Bad/Zone'}, {'max_attempts': 'x'},
                    {'max_attempts': 0}, {'max_attempts': 99}, {'retry_backoff_seconds': 'x'},
                    {'retry_backoff_seconds': 1}, {'retry_backoff_seconds': 999999}):
            with self.assertRaises(services.ServiceError, msg=bad):
                jobs.update_schedule(self.conn, self.uid, sid, bad)
        row = jobs.get_schedule(self.conn, sid, self.uid)
        self.assertEqual(row['cron'], '30 18 * * 1-5')
        # Another user cannot see or update it.
        self.assertIsNone(jobs.get_schedule(self.conn, sid, self.other_uid))
        with self.assertRaises(services.ServiceError):
            jobs.update_schedule(self.conn, self.other_uid, sid, {'name': 'Stolen'})
        self.assertFalse(jobs.delete_schedule(self.conn, self.other_uid, sid))
        self.assertEqual(jobs.get_schedule(self.conn, sid, self.uid)['name'], 'Evening run')
        # A no-op update returns the unchanged schedule.
        self.assertEqual(jobs.update_schedule(self.conn, self.uid, sid, {})['name'], 'Evening run')
        with self.assertRaises(services.ServiceError):
            jobs.update_schedule(self.conn, self.uid, 999999, {'name': 'x'})

    def test_delete_schedule(self):
        sid = self.create()
        self.assertTrue(jobs.delete_schedule(self.conn, self.uid, sid))
        self.assertIsNone(jobs.get_schedule(self.conn, sid, self.uid))
        self.assertFalse(jobs.delete_schedule(self.conn, self.uid, sid))

    def test_run_schedule_now_and_dedupe(self):
        sid = self.create(options={'limit': 3, 'refresh': False, 'read': False, 'send': False})
        job_id = jobs.run_schedule_now(self.conn, self.uid, sid)
        self.assertIsInstance(job_id, int)
        job = jobs.get_job(self.conn, job_id, self.uid)
        self.assertEqual(job['kind'], 'routine')
        self.assertEqual(job['identity_id'], self.ident)
        self.assertEqual(job['schedule_id'], sid)
        self.assertEqual(job['max_attempts'], 4)
        self.assertEqual(job['retry_backoff_seconds'], 120)
        self.assertEqual(job['payload'], {'limit': 3, 'refresh': False, 'read': False, 'send': False, 'manual': True})
        self.assertEqual(job['dedupe_key'], 'schedule-run:' + str(sid))
        sched = jobs.get_schedule(self.conn, sid, self.uid)
        self.assertEqual(sched['last_job_id'], job_id)
        self.assertIsNotNone(sched['last_run_at'])
        # While that job is active, run-now does not queue a duplicate.
        self.assertIsNone(jobs.run_schedule_now(self.conn, self.uid, sid))
        # After cancelling it, run-now works again.
        self.assertTrue(jobs.cancel_job(self.conn, self.uid, job_id))
        second = jobs.run_schedule_now(self.conn, self.uid, sid)
        self.assertIsInstance(second, int)
        self.assertNotEqual(second, job_id)
        with self.assertRaises(services.ServiceError):
            jobs.run_schedule_now(self.conn, self.other_uid, sid)
        with self.assertRaises(services.ServiceError):
            jobs.run_schedule_now(self.conn, self.uid, 999999)

    def test_run_due_schedules_advances_and_dedupes(self):
        # Default schedules also exist; create one controlled due schedule.
        sid = self.create(cron='0 9 * * *', options={'limit': 2, 'refresh': False, 'read': False, 'send': False})
        now = time.time()
        self.conn.execute('UPDATE schedules SET next_run_at = ? WHERE id = ?', (now - 5, sid))
        created = jobs.run_due_schedules(self.conn, now=now)
        self.assertEqual(len(created), 1)
        job = jobs.get_job(self.conn, created[0], self.uid)
        self.assertEqual((job['kind'], job['schedule_id'], job['identity_id']), ('routine', sid, self.ident))
        self.assertNotIn('manual', job['payload'])
        self.assertEqual(job['payload'], {'limit': 2, 'refresh': False, 'read': False, 'send': False})
        self.assertEqual(job['dedupe_key'], 'schedule:' + str(sid) + ':' + str(int(now - 5)))
        sched = jobs.get_schedule(self.conn, sid, self.uid)
        self.assertGreater(sched['next_run_at'], now)
        self.assertEqual(sched['last_job_id'], created[0])
        self.assertGreaterEqual(sched['last_run_at'], now)
        # Nothing else is due at the same instant.
        self.assertEqual(jobs.run_due_schedules(self.conn, now=now), [])
        # Force it due again while the job is still active: no second job, but time advances.
        self.conn.execute('UPDATE schedules SET next_run_at = ? WHERE id = ?', (now - 1, sid))
        self.assertEqual(jobs.run_due_schedules(self.conn, now=now), [])
        sched = jobs.get_schedule(self.conn, sid, self.uid)
        self.assertGreater(sched['next_run_at'], now)
        count = self.conn.execute('SELECT COUNT(*) AS n FROM jobs WHERE schedule_id = ?', (sid,)).fetchone()['n']
        self.assertEqual(count, 1)
        # A retrying active job also blocks a duplicate firing.
        jobs.claim_next(self.conn)
        claimed = self.conn.execute("SELECT * FROM jobs WHERE schedule_id = ?", (sid,)).fetchone()
        jobs.fail_job(self.conn, dict(claimed), 'temporary')
        self.conn.execute('UPDATE schedules SET next_run_at = ? WHERE id = ?', (now - 1, sid))
        self.assertEqual(jobs.run_due_schedules(self.conn, now=now), [])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) AS n FROM jobs WHERE schedule_id = ?', (sid,)).fetchone()['n'], 1)
        # After the active job completes, the next due firing creates a new job.
        self.conn.execute("UPDATE jobs SET status = 'succeeded', finished_at = ? WHERE schedule_id = ?", (now, sid))
        self.conn.execute('UPDATE schedules SET next_run_at = ? WHERE id = ?', (now - 1, sid))
        created = jobs.run_due_schedules(self.conn, now=now)
        self.assertEqual(len(created), 1)
        self.assertNotEqual(created[0], job['id'])

    def test_run_due_schedules_respects_paused_disabled_and_bad_cron(self):
        sid = self.create(kind='chase')
        now = time.time()
        self.conn.execute('UPDATE identities SET paused = 1 WHERE id = ?', (self.ident,))
        self.conn.execute('UPDATE schedules SET next_run_at = ? WHERE id = ?', (now - 1, sid))
        self.assertEqual(jobs.run_due_schedules(self.conn, now=now), [])
        sched = jobs.get_schedule(self.conn, sid, self.uid)
        self.assertGreater(sched['next_run_at'], now)
        self.assertIsNone(sched['last_job_id'])
        self.conn.execute('UPDATE identities SET paused = 0 WHERE id = ?', (self.ident,))
        # Disabled schedules are not selected at all.
        self.conn.execute('UPDATE schedules SET enabled = 0, next_run_at = ? WHERE id = ?', (now - 1, sid))
        self.assertEqual(jobs.run_due_schedules(self.conn, now=now), [])
        self.assertEqual(self.conn.execute('SELECT next_run_at FROM schedules WHERE id = ?', (sid,)).fetchone()[0], now - 1)
        # A corrupt expression disables the schedule rather than wedging the scheduler.
        self.conn.execute('UPDATE schedules SET enabled = 1, cron = ?, next_run_at = ? WHERE id = ?',
                          ('99 99 * * *', now - 1, sid))
        self.assertEqual(jobs.run_due_schedules(self.conn, now=now), [])
        self.assertEqual(jobs.get_schedule(self.conn, sid, self.uid)['enabled'], 0)


class ExecuteJobTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.ident = self.make_identity(self.uid, email='jane@example.com', label='Jane')

    def run_job(self, kind, payload=None, *, manual=False, job_id=1):
        if payload is None:
            payload = {}
        if manual:
            payload = {**payload, 'manual': True}
        return jobs.execute_job(self.app, self.conn, {
            'id': job_id, 'user_id': self.uid, 'identity_id': self.ident, 'kind': kind, 'payload': payload,
        })

    def test_routine_writes_without_network_or_mail(self):
        with self.app.app_context():
            with mock.patch('openincogni.services.roster.load_brokers', side_effect=AssertionError('network used')):
                result = self.run_job('routine', {'limit': 1, 'form_limit': 1, 'refresh': False,
                                                  'read': False, 'send': False})
            self.assertEqual(result['kind'], 'routine')
            self.assertEqual(result['letters_written'], 1)
            self.assertGreaterEqual(result['forms_written'], 0)
            self.assertNotIn('sent', result)
            state = services.require_state(self.ident)
            self.assertEqual(len(state['requests']), 2)  # one first letter + one form sheet
            self.assertEqual(sorted(r['state'] for r in state['requests'].values()), ['draft', 'draft'])
            self.assertEqual(sorted(bool(r.get('via') == 'form') for r in state['requests'].values()), [False, True])
            # Sending is off in this payload, but the job would only send when auto_send is enabled.
            self.assertNotIn('send_note', result)

    def test_routine_send_note_without_auto_send(self):
        with self.app.app_context():
            result = self.run_job('routine', {'limit': 1, 'form_limit': 1, 'refresh': False,
                                              'read': False, 'send': True})
            self.assertIn('Automatic sending is off', result['send_note'])
            # read=True without a mailbox simply skips reading.
            result = self.run_job('routine', {'limit': 1, 'form_limit': 1, 'refresh': False,
                                              'read': True, 'send': False})
            self.assertNotIn('replies_read', result)

    def test_paused_identity_skips_unless_manual(self):
        self.conn.execute('UPDATE identities SET paused = 1 WHERE id = ?', (self.ident,))
        result = self.run_job('prepare_letters', {'limit': 1})
        self.assertEqual(result, {'kind': 'prepare_letters', 'skipped': 'Identity is paused.'})
        with self.app.app_context():
            result = self.run_job('prepare_letters', {'limit': 1}, manual=True)
        self.assertEqual(result['written'], 1)

    def test_each_job_kind_is_wired(self):
        with self.app.app_context():
            prepared = self.run_job('prepare_letters', {'limit': 1})
            self.assertEqual(prepared['written'], 1)
            forms = self.run_job('prepare_forms', {'limit': 1})
            self.assertIn('written', forms)
            chased = self.run_job('chase')
            self.assertEqual(chased['kind'], 'chase')
            sent = self.run_job('send_queue', {'limit': 1})
            self.assertIn('No mailbox is configured', sent['send_note'])
            self.assertIn('sent', sent)
            with mock.patch('openincogni.services.op_refresh_brokers', return_value={'in_registry': 7}) as refresh:
                refreshed = self.run_job('refresh_registry')
            self.assertEqual(refreshed['in_registry'], 7)
            refresh.assert_called_once_with(self.ident)
            with self.assertRaises(services.ServiceError) as caught:
                self.run_job('sync_inbox')
            self.assertIn('No mailbox', str(caught.exception))
            with self.assertRaises(services.ServiceError):
                self.run_job('bogus_kind')
            with self.assertRaises(services.ServiceError):
                jobs.execute_job(self.app, self.conn, {'id': 1, 'user_id': self.uid, 'identity_id': None,
                                                      'kind': 'routine', 'payload': {}})
            with self.assertRaises(services.ServiceError):
                jobs.execute_job(self.app, self.conn, {'id': 1, 'user_id': self.uid,
                                                      'identity_id': 'deadbeefdeadbeef',
                                                      'kind': 'routine', 'payload': {}})

    def test_worker_thread_runs_and_completes_job(self):
        with self.app.app_context():
            job_id = jobs.enqueue(self.conn, user_id=self.uid, identity_id=self.ident, kind='prepared-noop'
                                  if False else 'prepare_letters', payload={'limit': 1, 'manual': True})
        stop = threading.Event()
        thread = threading.Thread(target=jobs._worker_loop, args=(self.app, stop, 0.02), daemon=True)
        thread.start()
        try:
            deadline = time.time() + 8
            row = None
            while time.time() < deadline:
                row = jobs.get_job(self.conn, job_id)
                if row and row['status'] in ('succeeded', 'failed'):
                    break
                time.sleep(0.05)
            self.assertIsNotNone(row)
            self.assertEqual(row['status'], 'succeeded', row.get('last_error'))
            self.assertEqual(row['result']['written'], 1)
        finally:
            stop.set()
            thread.join(timeout=3)
        self.assertFalse(thread.is_alive())

    def test_worker_loop_records_failures_for_retry(self):
        # sync_inbox without a mailbox fails; the worker records the error and retries.
        with self.app.app_context():
            job_id = jobs.enqueue(self.conn, user_id=self.uid, identity_id=self.ident, kind='sync_inbox',
                                  max_attempts=2, backoff=60, payload={'manual': True})
        stop = threading.Event()
        thread = threading.Thread(target=jobs._worker_loop, args=(self.app, stop, 0.02), daemon=True)
        thread.start()
        try:
            deadline = time.time() + 8
            row = None
            while time.time() < deadline:
                row = jobs.get_job(self.conn, job_id)
                if row and row['status'] != 'queued':
                    break
                time.sleep(0.05)
            self.assertEqual(row['status'], 'retrying')
            self.assertIn('No mailbox', row['last_error'])
            self.assertEqual(row['attempts'], 1)
        finally:
            stop.set()
            thread.join(timeout=3)


if __name__ == '__main__':
    unittest.main()
