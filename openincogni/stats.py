"""Statistics derived from an identity's engine state and the app database."""

from __future__ import annotations

import datetime as dt
import re
import time
from collections import Counter
from typing import Any

from .vendor.fuck_data_brokers import formcheck, laws, records, regions, tracker

# Labels come from engine tracker.request_states / STATE_WORDS. Group them for the dashboard.
RESOLVED_LABELS = {'they say deleted', 'they hold nothing', 'opted out, deletion unconfirmed', 'they say opted out'}
WAITING_LABELS = {'sent, waiting', 'they said "received"', 'you answered their excuse'}
ACTION_LABELS = {
    'letter written, not sent',
    'form sheet written, not submitted',
    'they want their form filled in',
    'their only form demands ID',
    'on hold, no email follow-up',
    'form follow-up written, not sent',
    'answer written, not sent',
    'their address is dead',
}
REFUSED_LABELS = {'refused twice'}

BUCKET_META = {
    'resolved': {'title': 'Closed', 'hint': 'Broker says deleted, holds nothing, or opted out'},
    'waiting': {'title': 'Waiting on broker', 'hint': 'Sent; the clock is running'},
    'action': {'title': 'Needs you', 'hint': 'Draft, form, reply, or bounce to handle'},
    'refused': {'title': 'Refused', 'hint': 'Refused twice; complaint route ready'},
    'other': {'title': 'Other', 'hint': 'Off the list or outside current coverage'},
}

REPLY_KINDS = (
    'done', 'no_record', 'suppressed', 'received', 'wants_id', 'wants_details',
    'use_form', 'click_link', 'refused', 'moved', 'bounced', 'unclear',
)

REPLY_RE = re.compile(r'  Reply: ([a-z_]+)\.')
LOG_DATE_RE = re.compile(r'^(\d{4}-\d{2}-\d{2})  ')
SENT_LINE_RE = re.compile(r'^(\d{4}-\d{2}-\d{2})  (.+) sent\.$')


def bucket_for_label(label: str) -> str:
    if label in RESOLVED_LABELS:
        return 'resolved'
    if label in REFUSED_LABELS:
        return 'refused'
    if label in WAITING_LABELS:
        return 'waiting'
    if label in ACTION_LABELS:
        return 'action'
    return 'other'


def upcoming_chase(state: dict[str, Any]) -> dict[str, Any]:
    """Read-only twin of ``tracker.chase``: what *would* be reminded or complained about right now.

    The engine's ``chase`` writes reminder drafts and mutates the state.  Views and statistics must not
    change anything (or write files), so they use this pure calculation instead.  The real chase job
    queues reminders and marks them as written.
    """
    out: dict[str, Any] = {'reminders': [], 'complaints': []}
    try:
        profile = state.get('profile')
        if not profile:
            return out
        requests = state.get('requests') or {}
        brokers = state.get('brokers') or {}
        skipped = set(state.get('skip', []) or [])
        queued = {item['ref'] for item in (state.get('mail') or [])}
        now = time.time()
        for request in requests.values():
            if request.get('broker') in skipped:
                continue
            try:
                if not regions.allowed(state, request):
                    continue
            except Exception:
                continue
            broker = brokers.get(request['broker']) or {}
            if not broker or broker.get('left_out'):
                continue
            waiting = tracker.waiting_for_reply(request)
            due = request.get('due_at') or 0
            if waiting and due and due < now and not request.get('reminded'):
                if broker.get('email'):
                    out['reminders'].append({
                        'ref': request['ref'], 'broker': broker.get('name', request['broker']),
                        'to': broker.get('email'), 'subject': '', 'body': '', 'draft': '', 'due_at': due,
                    })
                else:
                    try:
                        link = formcheck.request_form(state, request)
                    except Exception:
                        link = ''
                    if link:
                        out['reminders'].append({
                            'ref': request['ref'], 'broker': broker.get('name', request['broker']),
                            'form': link, 'body': '', 'due_at': due,
                        })
                continue
            if request['ref'] in queued:
                continue
            law = request.get('law', '')
            if law not in laws.REGULATOR:
                continue
            regulator, how = laws.REGULATOR[law]
            answers = request.get('answers') or []
            final_notice = 'final_notice' in answers and (request.get('notice_due') or 0) < now and request.get('state') not in ('done', 'no_record', 'suppressed')
            ignore = waiting and request.get('reminded') and request['reminded'] + tracker.SILENCE_DAYS * 86400 < now
            why = ''
            if final_notice:
                why = 'refused twice and ignored the final notice'
            elif ignore:
                why = ('never answered' if request.get('state') == 'sent' else 'did not carry it out') + ', even after a reminder'
            elif request.get('state') == 'id_wall':
                why = tracker.WALL_WHY
            if why and regulator:
                out['complaints'].append({
                    'ref': request['ref'], 'broker': broker.get('name', request['broker']), 'why': why,
                    'regulator': regulator, 'how': how,
                    'include': 'A screenshot of the form demanding the document, and the address of that page.' if why == tracker.WALL_WHY else
                    'Your original request (sent ' + time.strftime('%Y-%m-%d', time.gmtime(request.get('sent_at') or 0)) + '), anything the broker wrote back, and your reminder or final notice.',
                })
    except Exception:
        return out
    return out


def _week_start(day: dt.date) -> dt.date:
    return day - dt.timedelta(days=day.weekday())


def _follow_up_day(line: str) -> dt.date | None:
    """Date of a follow-up '... sent.' log line, ignoring first-letter 'Sent.' lines and not-sent notes."""
    match = SENT_LINE_RE.match(str(line or '').strip())
    if not match or match.group(2).rstrip().endswith('not'):
        return None
    try:
        return dt.date.fromisoformat(match.group(1))
    except ValueError:
        return None


def sent_by_week(state: dict[str, Any], weeks: int = 12, today: dt.date | None = None) -> list[dict[str, Any]]:
    """First letters and follow-ups sent per ISO week (Monday start), oldest first."""
    today = today or dt.datetime.now(dt.timezone.utc).date()
    this_week = _week_start(today)
    starts = [this_week - dt.timedelta(weeks=offset) for offset in range(weeks - 1, -1, -1)]
    counts = {start: {'first': 0, 'follow': 0} for start in starts}
    earliest = starts[0]

    def add(day_value: dt.date, key: str) -> None:
        week = _week_start(day_value)
        if week in counts:
            counts[week][key] += 1

    for request in state.get('requests', {}).values():
        sent_at = request.get('sent_at') or 0
        if sent_at:
            try:
                sent_day = dt.datetime.fromtimestamp(sent_at, dt.timezone.utc).date()
                if sent_day >= earliest:
                    add(sent_day, 'first')
            except (OverflowError, OSError, ValueError):
                pass
        for line in request.get('log', ()):
            day_value = _follow_up_day(line)
            if day_value is not None and day_value >= earliest:
                add(day_value, 'follow')

    out = []
    for start in starts:
        out.append({
            'start': start.isoformat(),
            'label': start.strftime('%b %d'),
            'first': counts[start]['first'],
            'follow': counts[start]['follow'],
            'total': counts[start]['first'] + counts[start]['follow'],
        })
    return out


def replies_by_kind(state: dict[str, Any]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for request in state.get('requests', {}).values():
        for line in request.get('log', ()):
            match = REPLY_RE.search(line)
            if match:
                counts[match.group(1)] += 1
    return {kind: counts.get(kind, 0) for kind in REPLY_KINDS if counts.get(kind)} | {
        kind: count for kind, count in counts.items() if kind not in REPLY_KINDS
    }


def identity_stats(state: dict[str, Any]) -> dict[str, Any]:
    """Everything the dashboards show for one identity. Never raises on a slightly odd state."""
    requests = state.get('requests') or {}
    try:
        labels = tracker.request_states(state) if requests else {}
    except Exception:
        labels = {}
    counts: Counter[str] = Counter(labels.values())
    buckets = {'resolved': 0, 'waiting': 0, 'action': 0, 'refused': 0, 'other': 0}
    for label in labels.values():
        buckets[bucket_for_label(label)] += 1

    brokers = state.get('brokers') or {}
    available_brokers = 0
    with_profile = 0
    try:
        visible = regions.available(state)
        available_brokers = len(visible)
        with_profile = sum(1 for broker in visible.values() if broker.get('email'))
    except Exception:
        available_brokers = len(brokers)
        with_profile = sum(1 for broker in brokers.values() if broker.get('email'))

    try:
        forms_waiting = len(records.forms_waiting(state))
    except Exception:
        forms_waiting = 0
    try:
        unsent_list = records.unsent(state)
    except Exception:
        unsent_list = []
    follow_ups = sum(1 for item in unsent_list if item['label'] != 'request')
    unsent_first = sum(1 for item in unsent_list if item['label'] == 'request')

    chase = upcoming_chase(state)
    complaints_ready = len(chase.get('complaints', []))
    reminders_ready = len(chase.get('reminders', []))

    now = time.time()
    overdue = 0
    for request in requests.values():
        try:
            broker = brokers.get(request['broker'], {})
            if (regions.allowed(state, request) and tracker.waiting_for_reply(request)
                    and request.get('due_at') and request['due_at'] < now and not broker.get('left_out')):
                overdue += 1
        except Exception:
            continue

    sent_any = sum(1 for request in requests.values() if request.get('sent_at'))
    replies = replies_by_kind(state)
    replied_requests = sum(1 for request in requests.values() if any('  Reply: ' in line for line in request.get('log', ())))
    outcomes = buckets['resolved'] + buckets['waiting'] + buckets['refused']
    completion_rate = round(100.0 * buckets['resolved'] / outcomes) if outcomes else 0
    response_rate = round(100.0 * replied_requests / sent_any) if sent_any else 0
    letters_sent = 0
    for request in requests.values():
        if request.get('sent_at'):
            letters_sent += 1
        letters_sent += sum(1 for line in request.get('log', ()) if _follow_up_day(line) is not None)

    # Resolved duration: sent_at to today for resolved requests (an approximation when logs are sparse).
    resolved_days = []
    for request in requests.values():
        label = labels.get(request['ref'], '')
        if label in RESOLVED_LABELS and request.get('sent_at'):
            resolved_days.append(max(0, (now - request['sent_at']) / 86400))
    avg_days = round(sum(resolved_days) / len(resolved_days), 1) if resolved_days else None

    first_sent_at = min((r.get('sent_at') or 0 for r in requests.values() if r.get('sent_at')), default=0)

    return {
        'has_profile': bool(state.get('profile')),
        'profile': state.get('profile') or {},
        'brokers_total': len(brokers),
        'brokers_known': available_brokers,
        'brokers_with_email': with_profile,
        'total_requests': len(requests),
        'sent_requests': sent_any,
        'states': dict(sorted(counts.items(), key=lambda item: (-item[1], item[0]))),
        'buckets': buckets,
        'bucket_meta': BUCKET_META,
        'overdue': overdue,
        'forms_waiting': forms_waiting,
        'queued_mail': len(unsent_list),
        'unsent_first_letters': unsent_first,
        'queued_follow_ups': follow_ups,
        'complaints_ready': complaints_ready,
        'reminders_ready': reminders_ready,
        'replies': replies,
        'replied_requests': replied_requests,
        'completion_rate': completion_rate,
        'response_rate': response_rate,
        'letters_sent': letters_sent,
        'avg_days_to_close': avg_days,
        'first_sent_at': first_sent_at,
        'by_week': sent_by_week(state),
        'refused_count': buckets['refused'],
        'resolved_count': buckets['resolved'],
        'to_read': list(state.get('to_read') or [])[-10:],
        'letters_warning_accepted': bool(state.get('letters_warning_accepted')),
        'skip_count': len(state.get('skip') or []),
        'business_enabled': bool(state.get('business')),
        'registered_only': bool(state.get('registered')),
        'avoid_apps': bool(state.get('avoid_apps')),
        'learned_rules': len(state.get('learned') or []),
    }


def aggregate(stats_list: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine per-identity stats for the portfolio overview and combined charts."""
    totals = {
        'identities': len(stats_list),
        'brokers_total': 0,
        'total_requests': 0,
        'sent_requests': 0,
        'letters_sent': 0,
        'overdue': 0,
        'forms_waiting': 0,
        'queued_mail': 0,
        'complaints_ready': 0,
        'resolved_count': 0,
        'refused_count': 0,
        'replied_requests': 0,
        'replies': Counter(),
        'buckets': {'resolved': 0, 'waiting': 0, 'action': 0, 'refused': 0, 'other': 0},
        'weeks': {},
    }
    for item in stats_list:
        totals['brokers_total'] = max(totals['brokers_total'], item['brokers_total'])
        for key in ('total_requests', 'sent_requests', 'letters_sent', 'overdue', 'forms_waiting',
                    'queued_mail', 'complaints_ready', 'resolved_count', 'refused_count', 'replied_requests'):
            totals[key] += item[key]
        for bucket, count in item['buckets'].items():
            totals['buckets'][bucket] += count
        for kind, count in item['replies'].items():
            totals['replies'][kind] += count
        for week in item['by_week']:
            slot = totals['weeks'].setdefault(week['start'], {'start': week['start'], 'label': week['label'], 'first': 0, 'follow': 0, 'total': 0})
            slot['first'] += week['first']
            slot['follow'] += week['follow']
            slot['total'] += week['total']

    outcomes = totals['buckets']['resolved'] + totals['buckets']['waiting'] + totals['buckets']['refused']
    totals['completion_rate'] = round(100.0 * totals['buckets']['resolved'] / outcomes) if outcomes else 0
    totals['response_rate'] = round(100.0 * totals['replied_requests'] / totals['sent_requests']) if totals['sent_requests'] else 0
    totals['replies'] = dict(totals['replies'])
    totals['by_week'] = [totals['weeks'][key] for key in sorted(totals['weeks'])]
    totals['needs_attention'] = totals['buckets']['action'] + totals['buckets']['refused']
    return totals
