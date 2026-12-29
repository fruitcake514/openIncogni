import datetime as dt
import time
import unittest

from tests.support import ALICE_EMAIL, AppTestCase

from openincogni import services, stats
from openincogni.vendor.fuck_data_brokers import laws, tracker


def _ts(day: int, month: int = 1, year: int = 2026) -> float:
    return dt.datetime(year, month, day, 12, 0, tzinfo=dt.timezone.utc).timestamp()


def sample_state(now: float | None = None) -> dict:
    now = time.time() if now is None else now
    day = 86400
    brokers = {
        'me-a': {'name': 'Alpha Data', 'email': 'a@alpha.example'},
        'me-b': {'name': 'Beta Lists', 'email': 'b@beta.example'},
        'me-c': {'name': 'Gamma Marketing', 'email': 'c@gamma.example'},
        'me-d': {'name': 'Delta People', 'email': 'd@delta.example'},
        'me-e': {'name': 'Epsilon Records', 'email': 'e@epsilon.example'},
        'me-f': {'name': 'Zeta Forms', 'email': ''},
        'me-g': {'name': 'Eta ID Wall', 'email': ''},
        'me-h': {'name': 'Theta Optout', 'email': 'h@theta.example'},
        'me-i': {'name': 'Iota Forms', 'email': ''},
    }

    def request(ref: str, broker: str, state: str, **extra):
        base = {'ref': ref, 'broker': broker, 'state': state, 'law': 'tx_541', 'subject': 's',
                'body': 'b', 'sent_at': 0, 'due_at': 0, 'answers': [], 'log': []}
        base.update(extra)
        return ref, base

    requests = dict([
        request('req-00000001', 'me-a', 'done', sent_at=now - 10 * day,
                log=['  Reply: done.']),
        request('req-00000002', 'me-b', 'sent', sent_at=now - 5 * day, due_at=now - day,
                log=['2026-01-05  Reminder sent.', '  Reply: received.']),
        request('req-00000003', 'me-c', 'draft'),
        request('req-00000004', 'me-d', 'refused', sent_at=now - 20 * day,
                answers=['final_notice'], notice_due=now - 100),
        request('req-00000005', 'me-e', 'no_record', sent_at=now - 7 * day,
                log=['  Reply: weird_kind.']),
        request('req-00000006', 'me-f', 'draft', via='form'),
        request('req-00000007', 'me-g', 'id_wall'),
        request('req-00000008', 'me-h', 'suppressed', sent_at=now - 3 * day),
        request('req-00000009', 'me-i', 'form'),
    ])
    return {
        'profile': {'name': 'Test Person', 'email': 'test@example.com', 'city': 'Austin',
                    'region': 'Texas', 'country': 'United States', 'place': 'texas'},
        'brokers': brokers,
        'requests': requests,
        'mail': [{'ref': 'req-00000002', 'label': 'reminder', 'subject': 'Reminder', 'body': 'Body', 'draft': 'x'}],
        'skip': ['me-skipped'],
        'learned': [['done', 'we erased it']],
        'to_read': ['req-00000004'],
    }


class BucketTests(unittest.TestCase):
    def test_labels_group_into_buckets(self):
        for label in stats.RESOLVED_LABELS:
            self.assertEqual(stats.bucket_for_label(label), 'resolved', label)
        for label in stats.WAITING_LABELS:
            self.assertEqual(stats.bucket_for_label(label), 'waiting', label)
        for label in stats.ACTION_LABELS:
            self.assertEqual(stats.bucket_for_label(label), 'action', label)
        self.assertEqual(stats.bucket_for_label('refused twice'), 'refused')
        self.assertEqual(stats.bucket_for_label('off the list, no further requests'), 'other')
        self.assertEqual(stats.bucket_for_label('anything else'), 'other')

    def test_bucket_labels_match_engine_state_words(self):
        # If the engine adds a state, this catches labels the dashboard would silently put in "Other".
        known = set(stats.RESOLVED_LABELS) | set(stats.WAITING_LABELS) | set(stats.ACTION_LABELS) | \
            stats.REFUSED_LABELS | {'off the list, no further requests', 'outside current regional coverage, no further requests'}
        for state, words in tracker.STATE_WORDS.items():
            if state == 'form_followup':
                continue  # tracker emits 'form follow-up written, not sent' for form_followup, in ACTION_LABELS
            self.assertIn(words, known, state)


class IdentityStatsTests(unittest.TestCase):
    def test_empty_and_malformed_states_do_not_raise(self):
        empty = stats.identity_stats({})
        self.assertFalse(empty['has_profile'])
        self.assertEqual(empty['total_requests'], 0)
        self.assertEqual(empty['completion_rate'], 0)
        self.assertEqual(empty['response_rate'], 0)
        self.assertIsNone(empty['avg_days_to_close'])
        self.assertEqual(empty['by_week'][-1]['total'], 0)
        # An older shape with no requests dict at all.
        odd = stats.identity_stats({'profile': None, 'brokers': {}})
        self.assertEqual(odd['buckets'], {'resolved': 0, 'waiting': 0, 'action': 0, 'refused': 0, 'other': 0})
        self.assertEqual(stats.upcoming_chase({}), {'reminders': [], 'complaints': []})

    def test_full_state_counts(self):
        now = time.time()
        state = sample_state(now)
        result = stats.identity_stats(state)
        self.assertTrue(result['has_profile'])
        self.assertEqual(result['brokers_total'], 9)
        self.assertEqual(result['brokers_known'], 9)
        self.assertEqual(result['brokers_with_email'], 6)
        self.assertEqual(result['total_requests'], 9)
        self.assertEqual(result['sent_requests'], 5)
        self.assertEqual(result['buckets'], {'resolved': 3, 'waiting': 1, 'action': 4, 'refused': 1, 'other': 0})
        self.assertEqual(result['resolved_count'], 3)
        self.assertEqual(result['refused_count'], 1)
        self.assertEqual(result['overdue'], 1)
        self.assertEqual(result['forms_waiting'], 2)
        self.assertEqual(result['queued_mail'], 2)
        self.assertEqual(result['unsent_first_letters'], 1)
        self.assertEqual(result['queued_follow_ups'], 1)
        self.assertEqual(result['reminders_ready'], 1)
        self.assertEqual(result['complaints_ready'], 2)
        self.assertEqual(result['replies'], {'done': 1, 'received': 1, 'weird_kind': 1})
        self.assertEqual(result['replied_requests'], 3)
        self.assertEqual(result['completion_rate'], 60)   # 3 resolved of 5 outcomes
        self.assertEqual(result['response_rate'], 60)     # 3 of 5 sent got a reply
        self.assertEqual(result['letters_sent'], 6)       # 5 first + 1 logged follow-up
        self.assertEqual(result['first_sent_at'], min(r['sent_at'] for r in state['requests'].values() if r['sent_at']))
        self.assertEqual(result['skip_count'], 1)
        self.assertEqual(result['learned_rules'], 1)
        self.assertEqual(result['to_read'], ['req-00000004'])
        self.assertIsNotNone(result['avg_days_to_close'])
        self.assertGreater(result['avg_days_to_close'], 2)
        self.assertEqual(len(result['by_week']), 12)
        # Sorted by count descending, then label.
        self.assertEqual(next(iter(result['states'].items())), ('form sheet written, not submitted', 1))
        self.assertEqual(sum(result['states'].values()), 9)

    def test_sent_by_week_buckets_and_cutoff(self):
        state = {
            'requests': {
                'req-00000001': {
                    'ref': 'req-00000001', 'broker': 'me-x', 'state': 'sent',
                    'sent_at': _ts(13),  # Tuesday of week starting Mon Jan 12
                    'log': ['2026-01-06  Reminder sent.', '2026-01-07  Final notice sent.',
                            '2025-12-20  Sent.', 'not a dated sent line'],
                },
                'req-00000002': {
                    'ref': 'req-00000002', 'broker': 'me-y', 'state': 'done',
                    'sent_at': _ts(5),  # Monday of week starting Jan 5
                    'log': [],
                },
            },
        }
        weeks = stats.sent_by_week(state, weeks=3, today=dt.date(2026, 1, 14))
        self.assertEqual([w['start'] for w in weeks], ['2025-12-29', '2026-01-05', '2026-01-12'])
        self.assertEqual([w['first'] for w in weeks], [0, 1, 1])
        # Jan 6 and Jan 7 log lines count as follow-ups; the Dec 20 line is outside the window.
        self.assertEqual([w['follow'] for w in weeks], [0, 2, 0])
        self.assertEqual([w['total'] for w in weeks], [0, 3, 1])
        self.assertEqual(weeks[-1]['label'], 'Jan 12')

    def test_replies_by_kind_keeps_known_order_then_unknown(self):
        state = {'requests': {
            'r1': {'log': ['  Reply: unclear.', '  Reply: done.', 'no match']},
            'r2': {'log': ['  Reply: done.', '  Reply: odd_new.', '  Reply: received.']},
        }}
        got = stats.replies_by_kind(state)
        self.assertEqual(list(got.items()), [('done', 2), ('received', 1), ('unclear', 1), ('odd_new', 1)])
        self.assertEqual(stats.replies_by_kind({'requests': {}}), {})

    def test_upcoming_chase_reminder_and_complaint(self):
        now = time.time()
        state = sample_state(now)
        chase = stats.upcoming_chase(state)
        self.assertEqual(len(chase['reminders']), 1)
        self.assertEqual(chase['reminders'][0]['ref'], 'req-00000002')
        self.assertEqual(chase['reminders'][0]['to'], 'b@beta.example')
        self.assertEqual({item['ref'] for item in chase['complaints']}, {'req-00000004', 'req-00000007'})
        by_ref = {item['ref']: item for item in chase['complaints']}
        self.assertEqual(by_ref['req-00000004']['regulator'], laws.REGULATOR['tx_541'][0])
        self.assertEqual(by_ref['req-00000007']['why'], tracker.WALL_WHY)

    def test_skipped_broker_is_left_out_of_chase(self):
        now = time.time()
        state = sample_state(now)
        state['skip'].append('me-b')
        chase = stats.upcoming_chase(state)
        self.assertEqual(chase['reminders'], [])
        # The overdue count still uses the engine's own filter (skip list is not part of regions.allowed here).
        result = stats.identity_stats(state)
        self.assertGreaterEqual(result['overdue'], 0)


class AggregateTests(unittest.TestCase):
    def test_aggregate_empty(self):
        totals = stats.aggregate([])
        self.assertEqual(totals['identities'], 0)
        self.assertEqual(totals['by_week'], [])
        self.assertEqual(totals['replies'], {})
        self.assertEqual(totals['completion_rate'], 0)
        self.assertEqual(totals['response_rate'], 0)
        self.assertEqual(totals['needs_attention'], 0)

    def test_aggregate_sums_and_rates(self):
        s1 = {
            'brokers_total': 10, 'total_requests': 5, 'sent_requests': 4, 'letters_sent': 6, 'overdue': 1,
            'forms_waiting': 1, 'queued_mail': 2, 'complaints_ready': 1, 'resolved_count': 2, 'refused_count': 1,
            'replied_requests': 2, 'buckets': {'resolved': 2, 'waiting': 1, 'action': 1, 'refused': 1, 'other': 0},
            'replies': {'done': 2, 'unclear': 1},
            'by_week': [{'start': '2026-01-05', 'label': 'Jan 05', 'first': 2, 'follow': 1, 'total': 3}],
        }
        s2 = {
            'brokers_total': 8, 'total_requests': 3, 'sent_requests': 2, 'letters_sent': 3, 'overdue': 0,
            'forms_waiting': 0, 'queued_mail': 1, 'complaints_ready': 0, 'resolved_count': 1, 'refused_count': 0,
            'replied_requests': 1, 'buckets': {'resolved': 1, 'waiting': 1, 'action': 1, 'refused': 0, 'other': 0},
            'replies': {'done': 1, 'received': 2},
            'by_week': [
                {'start': '2026-01-05', 'label': 'Jan 05', 'first': 1, 'follow': 0, 'total': 1},
                {'start': '2026-01-12', 'label': 'Jan 12', 'first': 2, 'follow': 1, 'total': 3},
            ],
        }
        totals = stats.aggregate([s1, s2])
        self.assertEqual(totals['identities'], 2)
        self.assertEqual(totals['brokers_total'], 10)  # max of broker universe sizes, not summed
        self.assertEqual(totals['total_requests'], 8)
        self.assertEqual(totals['sent_requests'], 6)
        self.assertEqual(totals['letters_sent'], 9)
        self.assertEqual(totals['overdue'], 1)
        self.assertEqual(totals['forms_waiting'], 1)
        self.assertEqual(totals['queued_mail'], 3)
        self.assertEqual(totals['complaints_ready'], 1)
        self.assertEqual(totals['resolved_count'], 3)
        self.assertEqual(totals['refused_count'], 1)
        self.assertEqual(totals['replied_requests'], 3)
        self.assertEqual(totals['buckets'], {'resolved': 3, 'waiting': 2, 'action': 2, 'refused': 1, 'other': 0})
        self.assertEqual(totals['replies'], {'done': 3, 'unclear': 1, 'received': 2})
        self.assertEqual(totals['completion_rate'], 50)  # 3 / (3 + 2 + 1)
        self.assertEqual(totals['response_rate'], 50)    # 3 / 6
        self.assertEqual(totals['needs_attention'], 3)   # action 2 + refused 1
        self.assertEqual([w['start'] for w in totals['by_week']], ['2026-01-05', '2026-01-12'])
        self.assertEqual(totals['by_week'][0], {'start': '2026-01-05', 'label': 'Jan 05', 'first': 3, 'follow': 1, 'total': 4})
        self.assertEqual(totals['by_week'][1], {'start': '2026-01-12', 'label': 'Jan 12', 'first': 2, 'follow': 1, 'total': 3})


class StatsAfterEngineOpsTests(AppTestCase):
    """One integration check that the stat helpers understand real engine state, not only fixtures."""

    def test_real_identity_flow(self):
        self.register()
        uid = self.user_id(ALICE_EMAIL)
        ident = self.make_identity(uid, email='jane@example.com', label='Jane')
        with self.app.app_context():
            made = services.op_prepare_letters(ident, limit=2)
            refs = [item['ref'] for item in made['letters']]
            services.op_mark_sent(ident, [refs[0]])
            services.op_read_reply(ident, refs[0], 'We have received your request. Your reference is CASE-123.')
            state = services.require_state(ident)
        result = stats.identity_stats(state)
        self.assertEqual(result['total_requests'], 2)
        self.assertEqual(result['sent_requests'], 1)
        self.assertEqual(result['queued_mail'], 1)
        self.assertEqual(result['unsent_first_letters'], 1)
        self.assertEqual(result['buckets']['action'], 1)  # the second prepared letter is still a draft
        self.assertEqual(result['replies'].get('received'), 1)
        self.assertEqual(result['replied_requests'], 1)
        self.assertEqual(result['response_rate'], 100)
        totals = stats.aggregate([result, result])
        self.assertEqual(totals['total_requests'], 4)
        self.assertEqual(totals['identities'], 2)


if __name__ == '__main__':
    unittest.main()
