"""Small, dependency-free 5-field cron expressions with timezone support.

Fields: minute hour day-of-month month day-of-week.  Supports ``*``, lists, ranges (``1-5``), steps
(``*/15``, ``0-30/10``, ``5/15``) and English month/weekday names.  Weekday 0 and 7 are Sunday.
When both day-of-month and day-of-week are restricted, a day matches if either matches (standard cron).
"""

from __future__ import annotations

import datetime as dt
from typing import Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MONTH_NAMES = {
    'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'may': 5, 'jun': 6,
    'jul': 7, 'aug': 8, 'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12,
}
DOW_NAMES = {'sun': 0, 'mon': 1, 'tue': 2, 'wed': 3, 'thu': 4, 'fri': 5, 'sat': 6}

FIELDS = (
    ('minute', 0, 59, {}),
    ('hour', 0, 23, {}),
    ('day of month', 1, 31, {}),
    ('month', 1, 12, MONTH_NAMES),
    ('day of week', 0, 6, DOW_NAMES),
)

DESCRIPTIONS = (
    (0, '*', '*', '*', '*', '*', 'Every minute'),
    (0, '*/5', '*', '*', '*', '*', 'Every 5 minutes'),
    (0, '*/15', '*', '*', '*', '*', 'Every 15 minutes'),
    (0, '*/30', '*', '*', '*', '*', 'Every 30 minutes'),
    (0, '0', '*', '*', '*', '*', 'Every hour'),
)


class CronError(ValueError):
    """A malformed cron expression."""


def _value(token: str, names: dict[str, int], low: int, high: int, label: str) -> int:
    token = token.strip().lower()
    if token in names:
        return names[token]
    if not token.isdigit():
        raise CronError(f'"{token}" is not a number in the {label} field.')
    number = int(token)
    if number < low or number > high:
        raise CronError(f'{number} is outside {low}-{high} for {label}.')
    return number


def _part(part: str, low: int, high: int, names: dict[str, int], label: str, allow_seven: bool = False) -> set[int]:
    step = 1
    body = part
    if '/' in part:
        body, _, raw_step = part.partition('/')
        if not raw_step.isdigit() or int(raw_step) == 0:
            raise CronError(f'Step in "{part}" must be a whole number above zero.')
        step = int(raw_step)
    if body in ('*', ''):
        start, end = low, high
    elif '-' in body:
        first, _, last = body.partition('-')
        start = _value(first, names, low, high + (1 if allow_seven else 0), label)
        end = _value(last, names, low, high + (1 if allow_seven else 0), label)
        if end < start:
            raise CronError(f'Range "{part}" runs backwards.')
    else:
        start = _value(body, names, low, high + (1 if allow_seven else 0), label)
        end = high if '/' in part else start
    values = set(range(start, end + 1, step))
    if allow_seven and 7 in values:
        values.discard(7)
        values.add(0)
    return values


def parse(expr: str) -> dict:
    """Parse a cron expression into its field sets."""
    text = ' '.join(str(expr or '').split())
    parts = text.split(' ')
    if len(parts) != 5:
        raise CronError('Use five fields: minute hour day-of-month month day-of-week (for example 0 9 * * *).')
    parsed: dict = {}
    for index, (part, (label, low, high, names)) in enumerate(zip(parts, FIELDS)):
        values: set[int] = set()
        for piece in part.split(','):
            if piece == '':
                raise CronError(f'Empty item in the {label} field.')
            values |= _part(piece, low, high, names, label, allow_seven=index == 4)
        if not values:
            raise CronError(f'The {label} field matches nothing.')
        parsed[label] = values
    parsed['dom_any'] = parts[2] == '*'
    parsed['dow_any'] = parts[4] == '*'
    parsed['text'] = text
    return parsed


def _day_matches(day: dt.date, parsed: dict) -> bool:
    if day.month not in parsed['month']:
        return False
    dom = day.day in parsed['day of month']
    dow = (day.weekday() + 1) % 7 in parsed['day of week']  # Python Monday=0; cron Sunday=0
    if parsed['dom_any'] and parsed['dow_any']:
        return True
    if parsed['dom_any']:
        return dow
    if parsed['dow_any']:
        return dom
    return dom or dow


def timezone(name: str):
    try:
        return ZoneInfo(str(name or 'UTC'))
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        raise CronError('Unknown timezone "' + str(name) + '". Use a name like Europe/Berlin or America/New_York.')


def next_after(expr: str | dict, after: float, tz_name: str = 'UTC') -> float:
    """The first matching moment strictly after ``after`` (a Unix timestamp), in the given timezone."""
    parsed = parse(expr) if isinstance(expr, str) else expr
    tz = timezone(tz_name)
    moment = dt.datetime.fromtimestamp(after, tz)
    candidate = moment.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    hours = sorted(parsed['hour'])
    minutes = sorted(parsed['minute'])
    start_day = candidate.date()
    for offset in range(0, 366 * 8):
        day = start_day + dt.timedelta(days=offset)
        if not _day_matches(day, parsed):
            continue
        for hour in hours:
            if offset == 0 and hour < candidate.hour:
                continue
            for minute in minutes:
                if offset == 0 and hour == candidate.hour and minute < candidate.minute:
                    continue
                local = dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
                stamp = local.timestamp()
                if stamp <= after:
                    continue
                # Skip local times that do not exist because clocks jumped forward.
                back = dt.datetime.fromtimestamp(stamp, tz)
                if (back.year, back.month, back.day, back.hour, back.minute) != (local.year, local.month, local.day, local.hour, local.minute):
                    continue
                return stamp
    raise CronError('That expression never matches a real date (check day and month).')


def describe(expr: str) -> str:
    """A friendly one-line description for the common cases, else the raw expression."""
    text = ' '.join(str(expr or '').split())
    for _, minute, hour, dom, month, dow, label in DESCRIPTIONS:
        if (minute, hour, dom, month, dow) == tuple(text.split(' ')):
            return label
    try:
        parsed = parse(text)
        if parsed['dom_any'] and parsed['dow_any'] and parsed['month'] == set(range(1, 13)):
            if len(parsed['minute']) == 1 and len(parsed['hour']) == 1:
                hour = next(iter(parsed['hour']))
                minute = next(iter(parsed['minute']))
                return f'Daily at {hour:02d}:{minute:02d}'
            if len(parsed['minute']) == 1 and len(parsed['hour']) == 24:
                return f'Every hour at :{next(iter(parsed["minute"])):02d}'
    except CronError:
        return text
    return text


def validate(expr: str) -> str:
    parse(expr)
    return ' '.join(str(expr).split())


def timezone_names() -> list[str]:
    """Common timezone names for the picker, UTC first."""
    names = ['UTC']
    try:
        import zoneinfo

        available = zoneinfo.available_timezones()
    except Exception:
        available = set()
    preferred = [
        'Pacific/Honolulu', 'America/Anchorage', 'America/Los_Angeles', 'America/Denver', 'America/Phoenix',
        'America/Chicago', 'America/Mexico_City', 'America/New_York', 'America/Toronto', 'America/Halifax',
        'America/Sao_Paulo', 'America/Argentina/Buenos_Aires', 'Atlantic/Azores', 'Europe/London', 'Europe/Dublin',
        'Europe/Lisbon', 'Europe/Paris', 'Europe/Berlin', 'Europe/Madrid', 'Europe/Rome', 'Europe/Amsterdam',
        'Europe/Brussels', 'Europe/Vienna', 'Europe/Warsaw', 'Europe/Stockholm', 'Europe/Oslo',
        'Europe/Copenhagen', 'Europe/Helsinki', 'Europe/Athens', 'Europe/Bucharest', 'Europe/Istanbul',
        'Europe/Kyiv', 'Africa/Lagos', 'Africa/Cairo', 'Africa/Johannesburg', 'Africa/Nairobi', 'Asia/Jerusalem',
        'Asia/Dubai', 'Asia/Karachi', 'Asia/Kolkata', 'Asia/Dhaka', 'Asia/Bangkok', 'Asia/Jakarta',
        'Asia/Singapore', 'Asia/Hong_Kong', 'Asia/Shanghai', 'Asia/Taipei', 'Asia/Seoul', 'Asia/Tokyo',
        'Australia/Perth', 'Australia/Adelaide', 'Australia/Brisbane', 'Australia/Sydney', 'Pacific/Auckland',
        'Pacific/Fiji',
    ]
    for name in preferred:
        if name not in names and (not available or name in available):
            names.append(name)
    for name in sorted(available):
        if name not in names and '/' in name and not name.startswith(('Etc/', 'SystemV/', 'US/', 'Canada/')):
            names.append(name)
    return names


def iter_between(expr: str, start: float, end: float, tz_name: str = 'UTC', limit: int = 1000) -> Iterable[float]:
    """Yield matching timestamps in (start, end], mostly for tests and previews."""
    parsed = parse(expr)
    cursor = start
    for _ in range(limit):
        nxt = next_after(parsed, cursor, tz_name)
        if nxt > end:
            return
        yield nxt
        cursor = nxt
