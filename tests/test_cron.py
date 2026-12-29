import datetime as dt
import unittest

from openincogni import cron


def ts(*args, tz=dt.timezone.utc) -> float:
    return dt.datetime(*args, tzinfo=tz).timestamp()


class CronParseTests(unittest.TestCase):
    def test_basic_fields(self):
        parsed = cron.parse('0 9 * * *')
        self.assertEqual(parsed['minute'], {0})
        self.assertEqual(parsed['hour'], {9})
        self.assertEqual(len(parsed['day of month']), 31)
        self.assertEqual(len(parsed['month']), 12)
        self.assertEqual(len(parsed['day of week']), 7)
        self.assertTrue(parsed['dom_any'])
        self.assertTrue(parsed['dow_any'])
        self.assertEqual(parsed['text'], '0 9 * * *')

    def test_lists_ranges_steps_and_names(self):
        parsed = cron.parse('*/15 8-10 * jan-mar mon-fri')
        self.assertEqual(parsed['minute'], {0, 15, 30, 45})
        self.assertEqual(parsed['hour'], {8, 9, 10})
        self.assertEqual(parsed['month'], {1, 2, 3})
        self.assertEqual(parsed['day of week'], {1, 2, 3, 4, 5})
        self.assertFalse(parsed['dow_any'])

        parsed = cron.parse('5/15 0 1,15 * 7')
        self.assertEqual(parsed['minute'], {5, 20, 35, 50})
        self.assertEqual(parsed['day of month'], {1, 15})
        self.assertEqual(parsed['day of week'], {0})  # 7 is Sunday

        self.assertEqual(cron.parse('0 0 * * 0,6')['day of week'], {0, 6})
        self.assertEqual(cron.parse('0 0 * * SUN')['day of week'], {0})
        self.assertEqual(cron.parse('0 0 1 JAN *')['month'], {1})

    def test_invalid_expressions(self):
        for expr in ('', '* * * *', '* * * * * *', '60 * * * *', '* 24 * * *', '* * 0 * *', '* * * 13 *',
                     '* * * * 8', '*/0 * * * *', '*/x * * * *', '5-1 * * * *', 'a * * * *', '* * * foo *',
                     '0,,5 * * * *', '* * * * monday'):
            with self.assertRaises(cron.CronError, msg=expr):
                cron.parse(expr)

    def test_validate_normalises_whitespace(self):
        self.assertEqual(cron.validate('  0   9 *  * * '), '0 9 * * *')
        with self.assertRaises(cron.CronError):
            cron.validate('nope')

    def test_describe(self):
        self.assertEqual(cron.describe('0 9 * * *'), 'Daily at 09:00')
        self.assertEqual(cron.describe('30 18 * * *'), 'Daily at 18:30')
        self.assertEqual(cron.describe('0 * * * *'), 'Every hour')
        self.assertEqual(cron.describe('15 * * * *'), 'Every hour at :15')
        self.assertEqual(cron.describe('*/5 * * * *'), 'Every 5 minutes')
        self.assertEqual(cron.describe('*/15 * * * *'), 'Every 15 minutes')
        self.assertEqual(cron.describe('0 */6 * * *'), '0 */6 * * *')
        self.assertEqual(cron.describe('bad'), 'bad')


class CronScheduleTests(unittest.TestCase):
    def test_next_after_daily_utc(self):
        base = ts(2026, 1, 1, 8, 0)
        self.assertEqual(cron.next_after('0 9 * * *', base), ts(2026, 1, 1, 9, 0))
        # Strictly after: exactly at 09:00 means tomorrow.
        self.assertEqual(cron.next_after('0 9 * * *', ts(2026, 1, 1, 9, 0)), ts(2026, 1, 2, 9, 0))
        # Seconds are ignored: 09:00:30 still means tomorrow 09:00.
        self.assertEqual(cron.next_after('0 9 * * *', ts(2026, 1, 1, 9, 0, 30)), ts(2026, 1, 2, 9, 0))

    def test_next_after_every_fifteen_minutes(self):
        base = ts(2026, 3, 4, 10, 7, 12)
        first = cron.next_after('*/15 * * * *', base)
        self.assertEqual(first, ts(2026, 3, 4, 10, 15))
        second = cron.next_after('*/15 * * * *', first)
        self.assertEqual(second, ts(2026, 3, 4, 10, 30))

    def test_timezone_winter_and_summer(self):
        # 09:00 New York is 14:00 UTC in January (EST, UTC-5) and 13:00 UTC in July (EDT, UTC-4).
        winter = cron.next_after('0 9 * * *', ts(2026, 1, 1, 0, 0), 'America/New_York')
        self.assertEqual(winter, ts(2026, 1, 1, 14, 0))
        summer = cron.next_after('0 9 * * *', ts(2026, 7, 1, 0, 0), 'America/New_York')
        self.assertEqual(summer, ts(2026, 7, 1, 13, 0))

    def test_weekdays_only(self):
        # 2026-01-02 is a Friday; next weekday run is Monday 2026-01-05 at 09:00.
        friday_after = cron.next_after('0 9 * * 1-5', ts(2026, 1, 2, 10, 0))
        self.assertEqual(friday_after, ts(2026, 1, 5, 9, 0))

    def test_day_of_month_or_day_of_week(self):
        # Standard cron: when both are restricted, a day matches if either matches.
        # 2026-01-01 is a Thursday. "0 0 13 * 5" fires on Friday Jan 2 (dow) and Friday Jan 13? Jan 13 is Tuesday.
        first = cron.next_after('0 0 13 * 5', ts(2026, 1, 1, 0, 0))
        self.assertEqual(first, ts(2026, 1, 2, 0, 0))  # Friday
        second = cron.next_after('0 0 13 * 5', first)
        self.assertEqual(second, ts(2026, 1, 9, 0, 0))  # next Friday
        # 13th of a month with no Friday on it: 2026-04-13 is a Monday.
        april = cron.next_after('0 0 13 * 5', ts(2026, 4, 10, 0, 0))
        self.assertEqual(april, ts(2026, 4, 13, 0, 0))

    def test_leap_day(self):
        # 2028 is a leap year; from 2026 the next Feb 29 is 2028.
        nxt = cron.next_after('0 0 29 2 *', ts(2026, 3, 1, 0, 0))
        self.assertEqual(nxt, ts(2028, 2, 29, 0, 0))

    def test_impossible_date_raises(self):
        with self.assertRaises(cron.CronError):
            cron.next_after('0 0 31 2 *', ts(2026, 1, 1, 0, 0))

    def test_unknown_timezone(self):
        with self.assertRaises(cron.CronError):
            cron.next_after('0 9 * * *', 0, 'Mars/Olympus_Mons')
        with self.assertRaises(cron.CronError):
            cron.timezone('Not/AZone')

    def test_iter_between(self):
        start = ts(2026, 1, 1, 0, 0)
        end = ts(2026, 1, 1, 3, 0)
        got = list(cron.iter_between('0 * * * *', start, end))
        self.assertEqual(len(got), 3)
        self.assertEqual(got[0], ts(2026, 1, 1, 1, 0))
        self.assertEqual(got[-1], ts(2026, 1, 1, 3, 0))
        # Limit is honoured.
        self.assertEqual(len(list(cron.iter_between('* * * * *', start, end, limit=5))), 5)

    def test_timezone_names(self):
        names = cron.timezone_names()
        self.assertEqual(names[0], 'UTC')
        self.assertIn('Europe/Berlin', names)
        self.assertIn('America/New_York', names)
        self.assertEqual(len(names), len(set(names)))
