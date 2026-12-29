"""Identity operations: the bridge between app records and the vendored engine.

Every function here works on one identity.  Engine changes run inside ``engine_transaction`` which takes
the per-identity lock, points the engine at that identity's folder and saves atomically.
"""

from __future__ import annotations

import json
import math
import time
from collections import Counter
from typing import Any, Iterable

from . import audit, engine_ctx, mailbox, stats
from .security import new_identity_id
from .vendor.fuck_data_brokers import (
    addresses, clock, coverage, errors as engine_errors, formcheck, inbound, kinds, laws, outbound,
    pages, person, records, regions, replies, roster, telecom, templates, tracker,
)

REF_TOKEN_RE = None  # built lazily below to keep imports light

# The identity accent colours offered in the UI (CSS has matching [data-color] rules, no inline styles).
PALETTE = ('#0e9f6e', '#2563eb', '#7c3aed', '#db2777', '#ea580c', '#ca8a04', '#0891b2', '#475569')
DEFAULT_COLOR = PALETTE[0]


class ServiceError(Exception):
    """A problem the person can read and act on."""


def _ref_re():
    global REF_TOKEN_RE
    if REF_TOKEN_RE is None:
        import re

        REF_TOKEN_RE = re.compile(r'^req-[0-9a-f]{8}(?::[a-z0-9_-]+)?$')
    return REF_TOKEN_RE


# --------------------------------------------------------------------------------------------
# Identity records
# --------------------------------------------------------------------------------------------

def get_identity(conn, identity_id: str, user_id: int | None = None) -> dict[str, Any] | None:
    if not engine_ctx.valid_identity_id(identity_id):
        return None
    if user_id is None:
        row = conn.execute('SELECT * FROM identities WHERE id = ?', (identity_id,)).fetchone()
    else:
        row = conn.execute('SELECT * FROM identities WHERE id = ? AND user_id = ?', (identity_id, user_id)).fetchone()
    return dict(row) if row else None


def list_identities(conn, user_id: int) -> list[dict[str, Any]]:
    rows = conn.execute('SELECT * FROM identities WHERE user_id = ? ORDER BY created_at, id', (user_id,)).fetchall()
    return [dict(row) for row in rows]


def create_identity(conn, user_id: int, data: dict[str, Any]) -> str:
    """Create the app record and the engine home, apply the profile, and add default schedules."""
    from . import jobs

    label = ' '.join(str(data.get('label') or '').split())[:80]
    if not label:
        raise ServiceError('Give this identity a name, such as "Alex — personal" or "Work profile".')
    color = str(data.get('color') or DEFAULT_COLOR)
    if color not in PALETTE:
        color = DEFAULT_COLOR
    notes = str(data.get('notes') or '')[:2000]
    now = time.time()
    identity_id = new_identity_id()
    conn.execute(
        'INSERT INTO identities(id, user_id, label, color, notes, created_at, updated_at) VALUES(?,?,?,?,?,?,?)',
        (identity_id, user_id, label, color, notes, now, now),
    )
    try:
        engine_ctx.identity_dir(identity_id)  # create the private folder before the first write
        op_set_profile(identity_id, data, conn=conn)
        jobs.ensure_default_schedules(conn, user_id, identity_id, data.get('timezone') or 'UTC')
    except Exception:
        # Do not leave a half-created identity behind.
        try:
            import shutil

            shutil.rmtree(engine_ctx.identity_dir(identity_id), ignore_errors=True)
        except Exception:
            pass
        conn.execute('DELETE FROM identities WHERE id = ?', (identity_id,))
        raise
    return identity_id


def delete_identity(conn, identity_id: str) -> None:
    import shutil

    conn.execute('DELETE FROM identities WHERE id = ?', (identity_id,))
    if engine_ctx.valid_identity_id(identity_id):
        shutil.rmtree(engine_ctx.identity_dir(identity_id), ignore_errors=True)


def update_identity_meta(conn, identity_id: str, data: dict[str, Any]) -> None:
    fields = []
    params: list[Any] = []
    label = ' '.join(str(data.get('label') or '').split())[:80]
    if label:
        fields.append('label = ?')
        params.append(label)
    color = str(data.get('color') or '')
    if color in PALETTE:
        fields.append('color = ?')
        params.append(color)
    if 'notes' in data:
        fields.append('notes = ?')
        params.append(str(data.get('notes') or '')[:2000])
    if not fields:
        return
    params.extend([time.time(), identity_id])
    conn.execute('UPDATE identities SET ' + ', '.join(fields) + ', updated_at = ? WHERE id = ?', params)


def update_identity_automation(conn, identity_id: str, data: dict[str, Any]) -> None:
    fields = []
    params: list[Any] = []
    if 'paused' in data:
        fields.append('paused = ?')
        params.append(1 if data['paused'] else 0)
    if 'auto_send' in data:
        fields.append('auto_send = ?')
        params.append(1 if data['auto_send'] else 0)
    if 'ai_mode' in data:
        mode = str(data['ai_mode'] or 'suggest')
        if mode not in ('off', 'suggest', 'draft', 'auto'):
            raise ServiceError('Choose a valid AI mode.')
        fields.append('ai_mode = ?')
        params.append(mode)
    if 'daily_send_limit' in data:
        try:
            limit = int(data['daily_send_limit'])
        except (TypeError, ValueError):
            raise ServiceError('Daily send limit must be a whole number between 1 and 200.')
        if not 1 <= limit <= 200:
            raise ServiceError('Daily send limit must be between 1 and 200.')
        fields.append('daily_send_limit = ?')
        params.append(limit)
    if not fields:
        return
    params.extend([time.time(), identity_id])
    conn.execute('UPDATE identities SET ' + ', '.join(fields) + ', updated_at = ? WHERE id = ?', params)


# --------------------------------------------------------------------------------------------
# Reading state
# --------------------------------------------------------------------------------------------

def read_state(identity_id: str) -> tuple[dict[str, Any] | None, str]:
    return engine_ctx.try_read_state(identity_id)


def require_state(identity_id: str) -> dict[str, Any]:
    state, problem = read_state(identity_id)
    if state is None:
        raise ServiceError('This identity\'s records cannot be read: ' + (problem or 'unknown problem'))
    return state


# --------------------------------------------------------------------------------------------
# Profile, preferences, broker list
# --------------------------------------------------------------------------------------------

def op_set_profile(identity_id: str, data: dict[str, Any], conn=None) -> dict[str, Any]:
    """Save who the person is.  Existing unsent letters are rewritten with the new details."""
    with engine_ctx.engine_transaction(identity_id) as state:
        previous = dict(state.get('profile') or {})
        profile = person.set_profile(
            state,
            name=data.get('name', ''),
            email=data.get('email', ''),
            city=data.get('city', ''),
            region=data.get('region', ''),
            country=data.get('country', ''),
            place=data.get('place', ''),
            email2=data.get('email2', ''),
            reply_only=bool(data.get('reply_only')),
            alias_domain=data.get('alias_domain', ''),
            own_domain=data.get('own_domain', ''),
        )
        engine_ctx.ensure_brokers(state)
        if regions.region(profile):
            roster.load_regional(state)
        elif previous.get('place') in regions.PLACES:
            # Moved out of a regional campaign: bring back the ordinary list from the bundled snapshot.
            roster.forget(state, dict.fromkeys(registry_left_out(), ''))
            engine_ctx.load_shipped_brokers(state)
        redrafted = tracker.redraft(state) if state.get('requests') else []
        result = dict(profile)
    if conn is not None:
        sync_mailbox_email(conn, identity_id, profile['email'])
    return {'profile': result, 'redrafted': redrafted}


def registry_left_out() -> set[str]:
    from .vendor.fuck_data_brokers import registry

    return registry.left_out(registry.corrections())


def sync_mailbox_email(conn, identity_id: str, email: str) -> None:
    """Keep the saved mailbox and mail.json in step when the identity's address changes."""
    row = mailbox.get_mailbox(conn, identity_id)
    if not row:
        return
    conn.execute('UPDATE mailboxes SET email = ?, updated_at = ? WHERE identity_id = ?', (email, time.time(), identity_id))
    row = mailbox.get_mailbox(conn, identity_id)
    engine_ctx.write_mail_json(identity_id, mailbox.mailbox_meta(row))


def op_set_language(identity_id: str, language: str) -> list[str]:
    language = 'de' if str(language or '').strip().lower() == 'de' else ''
    with engine_ctx.engine_transaction(identity_id) as state:
        person.need_profile(state)
        if language == 'de' and person.law_of(state) not in templates.GERMAN_LAWS:
            raise ServiceError('German first letters are only available for the European Union, Austria, the Netherlands, Sweden or France. '
                               'Letters for the chosen place stay in English.')
        state['profile'].pop('language', None)
        if language == 'de':
            state['profile']['language'] = 'de'
        rewritten = tracker.redraft(state)
    return rewritten


def op_set_flag(identity_id: str, flag: str, value: Any) -> dict[str, Any]:
    with engine_ctx.engine_transaction(identity_id) as state:
        if flag == 'business':
            return roster.business(state, bool(value))
        if flag == 'registered':
            return roster.registered(state, bool(value))
        if flag == 'apps':
            return roster.app_policy(state, bool(value))
        raise ServiceError('Unknown preference.')


def op_add_broker(identity_id: str, name: str, email: str, website: str = '') -> str:
    with engine_ctx.engine_transaction(identity_id) as state:
        person.need_profile(state)
        return roster.add_broker(state, name, email, website)


def op_skip(identity_id: str, text: str, undo: bool = False) -> dict[str, Any]:
    with engine_ctx.engine_transaction(identity_id) as state:
        return roster.skip_brokers(state, text, undo)


def op_fix(identity_id: str, text: str, email: str | None, page: str | None, undo: bool = False) -> dict[str, Any]:
    with engine_ctx.engine_transaction(identity_id) as state:
        return roster.fix_broker(state, text, email, page, undo)


def op_refresh_brokers(identity_id: str) -> dict[str, Any]:
    with engine_ctx.engine_transaction(identity_id) as state:
        person.need_profile(state)
        return roster.load_brokers(state)


# --------------------------------------------------------------------------------------------
# Letters, forms, sending, replies
# --------------------------------------------------------------------------------------------

def _clean_limit(value: Any, default: int, low: int = 1, high: int = 500) -> int:
    try:
        number = int(default if value in (None, '') else value)
    except (TypeError, ValueError):
        raise ServiceError('Limit must be a whole number between ' + str(low) + ' and ' + str(high) + '.')
    if not low <= number <= high:
        raise ServiceError('Limit must be between ' + str(low) + ' and ' + str(high) + '.')
    return number


def _letter_summary(state: dict[str, Any], requests_made: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for request in requests_made:
        broker = state['brokers'].get(request['broker'], {})
        out.append({
            'ref': request['ref'], 'broker': broker.get('name', request['broker']), 'broker_key': request['broker'],
            'email': broker.get('email', ''), 'subject': request.get('subject', ''), 'subject_line': request.get('subject', ''),
            'state': request.get('state', 'draft'), 'via': request.get('via', ''),
        })
    return out


def op_prepare_letters(identity_id: str, *, limit: Any = 20, match: str = '', kind: str = '',
                       everything: bool = False, registered: bool = False) -> dict[str, Any]:
    limit = _clean_limit(limit, 20)
    match = ' '.join(str(match or '').split())[:120]
    try:
        kind = kinds.chosen(kind)
    except engine_errors.Oops as problem:
        raise ServiceError(str(problem)) from problem
    with engine_ctx.engine_transaction(identity_id) as state:
        person.need_profile(state)
        engine_ctx.ensure_brokers(state)
        made = tracker.prepare(state, limit, match, everything=bool(everything), kind=kind, registered=bool(registered))
        return {
            'written': len(made),
            'letters': _letter_summary(state, made),
            'needs_warning': tracker.needs_letters_warning(state),
            'warning': tracker.LETTERS_WARNING,
        }


def op_prepare_forms(identity_id: str, *, limit: Any = 10, match: str = '', kind: str = '',
                     registered: bool = False) -> dict[str, Any]:
    limit = _clean_limit(limit, 10)
    match = ' '.join(str(match or '').split())[:120]
    try:
        kind = kinds.chosen(kind)
    except engine_errors.Oops as problem:
        raise ServiceError(str(problem)) from problem
    with engine_ctx.engine_transaction(identity_id) as state:
        person.need_profile(state)
        engine_ctx.ensure_brokers(state)
        made = tracker.prepare_forms(state, limit, match, registered=registered, kind=kind)
        return {'written': len(made), 'forms': _letter_summary(state, made), 'total_waiting': len(records.forms_waiting(state))}


def op_prepare_for_broker(identity_id: str, key: str, *, form: bool = False) -> dict[str, Any]:
    """Write one letter or form sheet for a specific broker from the broker browser."""
    with engine_ctx.engine_transaction(identity_id) as state:
        person.need_profile(state)
        broker = state['brokers'].get(key)
        if not broker:
            raise ServiceError('That broker is not on this identity\'s list.')
        made = tracker.prepare(state, 1, broker['name'], forms=form, keys=[key])
        result: dict[str, Any] = {
            'written': len(made),
            'items': _letter_summary(state, made),
            'needs_warning': tracker.needs_letters_warning(state),
            'warning': tracker.LETTERS_WARNING,
        }
        if not made:
            result['reason'] = _why_not_written(state, key, broker, form)
        return result


def _why_not_written(state: dict[str, Any], key: str, broker: dict[str, Any], form: bool) -> str:
    name = broker.get('name', key)
    existing = [r for r in state['requests'].values() if r['broker'] == key]
    if existing and not form:
        return name + ' already has a request (' + existing[-1]['ref'] + ').'
    if key in set(state.get('skip', [])):
        return name + ' is skipped for this identity.'
    if key.startswith('tel-'):
        return name + ' is a phone company. Letters to a carrier are only written after you mark it as your own carrier.'
    if key.startswith('app-') and roster.apps_avoided(state):
        return 'App and platform emails are turned off for this identity. Turn them on in Settings to write to ' + name + '.'
    if broker.get('business') and not state.get('business'):
        return name + ' sells work-contact details. Turn on "work-contact sellers" in Settings to include it.'
    if state.get('registered') and key not in roster.registered_keys(state):
        return 'Only brokers on a government registry are included. ' + name + ' is not on one.'
    if not regions.visible(state, key) or not regions.allowed(state, {'broker': key, 'regional_place': regions.region(state.get('profile') or {})}):
        return name + ' is outside the coverage for this identity\'s location.'
    if form and not (not broker.get('email') and addresses.form_url(broker)):
        return name + ' takes requests by email, so there is no form sheet to prepare.'
    if not form and not broker.get('email'):
        return name + ' publishes no privacy email address; use its form instead if it has one.'
    if broker.get('same_as'):
        return name + ' is a duplicate listing of another broker.'
    return name + ' could not be included. Check its coverage, type and contact details.'


def _mail_token(ref: str, label: str = '') -> str:
    """Engine token for one queued email.

    The engine treats a bare reference as "the first letter / form for this request", while
    ``REF:LABEL`` names one of several follow-ups. The first letter's queue label is
    ``request``, so it must not be appended as if it were a follow-up label.
    """
    ref = str(ref or '').strip().lower()
    label = str(label or '').strip().lower()[:60]
    if label in ('', 'request'):
        return ref
    return ref + ':' + label


def op_mark_sent(identity_id: str, refs: list[str]) -> list[str]:
    cleaned = []
    for ref in refs:
        token = str(ref or '').strip().lower()
        if token == 'all':
            cleaned.append('all')
        elif token.endswith(':request'):
            cleaned.append(token[:-len(':request')])
        elif _ref_re().fullmatch(token):
            cleaned.append(token)
        elif token:
            raise ServiceError('"' + str(ref)[:40] + '" is not a request reference.')
    if not cleaned:
        raise ServiceError('Choose at least one letter or form to mark as sent.')
    with engine_ctx.engine_transaction(identity_id) as state:
        done = tracker.record_sent(state, cleaned)
    if not done:
        raise ServiceError('Nothing was waiting to send for that reference. Reload the page and try again.')
    return done


def op_set_aside(identity_id: str, ref: str, label: str = '') -> dict[str, Any]:
    token = _mail_token(ref, label or '')
    if not _ref_re().fullmatch(token):
        raise ServiceError('That is not a valid request reference.')
    with engine_ctx.engine_transaction(identity_id) as state:
        result = roster.skip_brokers(state, token)
        return {'set_aside': list(result.get('set_aside') or []), 'brokers': list(result.get('brokers') or []),
                'skipped_now': bool(result.get('skipped_now'))}


def op_set_their_ref(identity_id: str, ref: str, number: str) -> dict[str, Any]:
    ref = str(ref or '').strip().lower()
    number = ' '.join(str(number or '').split())
    if not engine_ctx.valid_ref(ref):
        raise ServiceError('That is not a valid request reference.')
    if not number:
        raise ServiceError('Enter the reference the broker gave you.')
    if len(number) > 80 or any(ord(char) < 32 for char in number):
        raise ServiceError('That reference is too long or contains invalid characters.')
    with engine_ctx.engine_transaction(identity_id) as state:
        request = state['requests'].get(ref)
        if not request:
            raise ServiceError('No request with that reference exists on this identity.')
        updated = tracker.set_their_ref(state, ref, number)
    return {'ref': ref, 'their_ref': updated.get('their_ref', number)}


def op_teach(identity_id: str, kind: str, phrase: str) -> dict[str, Any]:
    with engine_ctx.engine_transaction(identity_id) as state:
        return replies.teach(state, str(kind or '').strip(), str(phrase or ''))


def op_teach_and_reread(identity_id: str, ref: str, text: str, kind: str, phrase: str, *, sender: str = '', automatic: bool = False) -> dict[str, Any]:
    """Teach a phrase only when it really makes the engine read this reply as ``kind``, then read again."""
    kind = str(kind or '').strip().lower()
    phrase = ' '.join(addresses.printable(phrase).lower().split())
    text = str(text or '')
    if not text.strip():
        raise ServiceError('The reply text is needed to apply this suggestion.')
    with engine_ctx.engine_transaction(identity_id) as state:
        request = state['requests'].get(str(ref or '').strip())
        if not request:
            raise ServiceError('No request with that reference exists on this identity.')
        problem = replies.not_a_rule(kind, phrase)
        if problem:
            raise ServiceError(problem)
        broker = state['brokers'].get(request['broker'], {})
        theirs = replies.without_our_words(text, replies.our_letters(state, request))
        rules = [*state.get('learned', []), [kind, phrase]]
        try:
            simulated = replies.classify(theirs, rules, automatic, letter=request['body'], company=broker.get('name', ''))
        except Exception:
            simulated = 'unclear'
        if simulated != kind:
            raise ServiceError('Those words do not make the reply read as "' + kind.replace('_', ' ') + '". '
                               'Choose 2–12 words copied in order from the reply that clearly signal that meaning.')
        replies.teach(state, kind, phrase)
        result = replies.read_reply(state, request['ref'], text, automatic=automatic, sender=sender)
    return result


def op_chase(identity_id: str) -> dict[str, Any]:
    with engine_ctx.engine_transaction(identity_id) as state:
        person.need_profile(state)
        return tracker.chase(state)


def op_routine(identity_id: str, *, limit: Any = 20, refresh: bool = False, form_limit: Any = 10) -> dict[str, Any]:
    """No-decision maintenance: optionally refresh the list, write letters and forms, write reminders."""
    limit = _clean_limit(limit, 20)
    form_limit = _clean_limit(form_limit, 10)
    notes: list[str] = []
    result: dict[str, Any] = {}
    with engine_ctx.engine_transaction(identity_id) as state:
        profile = person.need_profile(state)
        engine_ctx.ensure_brokers(state)
        if refresh:
            try:
                refreshed = roster.load_brokers(state)
                result['refreshed'] = refreshed
            except Exception as problem:  # keep the list we have
                notes.append('The broker list was not refreshed: ' + (str(problem) or type(problem).__name__)[:160])
        if regions.region(profile) and not state.get('business'):
            notes.append(regions.TIP)
        made = tracker.prepare(state, limit)
        forms = tracker.prepare_forms(state, form_limit)
        chased = tracker.chase(state)
        result.update({
            'letters_written': len(made),
            'forms_written': len(forms),
            'reminders_written': len(chased.get('reminders', [])),
            'complaints_ready': len(chased.get('complaints', [])),
            'forms_waiting': len(records.forms_waiting(state)),
            'waiting_to_send': len(records.unsent(state)),
            'needs_warning': tracker.needs_letters_warning(state),
            'learning_required': tracker.needs_letters_warning(state) and bool(made),
        })
        if result['learning_required']:
            notes.append(tracker.LETTERS_WARNING + ' Confirm this on the Send page once; scheduled sends follow that answer.')
    result['notes'] = notes
    return result


# --- Mailbox-backed operations -------------------------------------------------------------

def _mailbox_context(conn, box, identity_id: str) -> tuple[dict[str, Any], dict[str, Any], str, str]:
    stale = mailbox.get_mailbox(conn, identity_id)
    if not stale:
        raise ServiceError('No mailbox is configured for this identity yet. Add your SMTP and IMAP settings in Settings → Mailbox.')
    state = require_state(identity_id)
    profile = state.get('profile')
    if not profile:
        raise ServiceError('Set up this identity\'s profile before configuring or using a mailbox.')
    if str(stale['email']).lower() != str(profile.get('email', '')).lower():
        conn.execute('UPDATE mailboxes SET email = ?, updated_at = ? WHERE identity_id = ?', (profile['email'], time.time(), identity_id))
        stale = mailbox.get_mailbox(conn, identity_id)
    meta = mailbox.mailbox_meta(stale)
    engine_ctx.write_mail_json(identity_id, meta)
    smtp_pw, imap_pw = mailbox.passwords(stale, box)
    if not smtp_pw:
        raise ServiceError('The saved mailbox password cannot be read. Re-enter it in Settings → Mailbox.')
    return stale, meta, smtp_pw or '', imap_pw or smtp_pw


def op_send(identity_id: str, conn, box, *, limit: Any = 20, accept_warning: bool = False,
            followups_only: bool = False) -> dict[str, Any]:
    """Send queued mail through the identity's SMTP server.

    ``accept_warning`` records the person's explicit confirmation of the first-letters warning.
    ``followups_only`` sends only replies/reminders already queued (used by AI auto-send).
    """
    limit = _clean_limit(limit, 20)
    row, meta, smtp_pw, _ = _mailbox_context(conn, box, identity_id)
    with engine_ctx.engine_transaction(identity_id) as state:
        person.need_profile(state)
        if accept_warning and not followups_only and tracker.needs_letters_warning(state):
            tracker.accept_letters_warning(state)
        warn_open = tracker.needs_letters_warning(state)
        allow_new = not warn_open and not followups_only
        queued = records.unsent(state)
        has_new = any(item['label'] == 'request' for item in queued)
        if not followups_only:
            has_new = has_new and warn_open
        else:
            has_new = False
        sendable = queued if allow_new else [item for item in queued if item['label'] != 'request']
        if not sendable:
            message = tracker.LETTERS_WARNING if has_new else 'no email is waiting to go.'
            return {
                'sent': [], 'refused': [], 'bounced': [], 'results': [],
                'held_new': has_new, 'needs_warning': has_new, 'held': [],
                'warning': tracker.LETTERS_WARNING, 'note': 'Nothing was sent: ' + message,
            }
        results = tracker.send_all(state, limit, password=smtp_pw, first_letters=allow_new,
                                   scheduled=followups_only)
        held = tracker.held(state)
    refused = [line for line in results if tracker.REFUSED in line]
    bounced = [line for line in results if '(bounced:' in line]
    sent = [line for line in results if line not in refused and line not in bounced]
    return {
        'sent': sent, 'refused': refused, 'bounced': bounced, 'results': results,
        'held_new': has_new, 'needs_warning': warn_open and has_new if followups_only else has_new,
        'warning': tracker.LETTERS_WARNING, 'held': sorted(set(held.values())),
    }


def op_send_followups(identity_id: str, conn, box, *, limit: Any = 20) -> dict[str, Any]:
    return op_send(identity_id, conn, box, limit=limit, accept_warning=False, followups_only=True)


FIRST_LETTER_LINE = None


def _is_first_letter_result(line: str) -> bool:
    global FIRST_LETTER_LINE
    if FIRST_LETTER_LINE is None:
        import re

        FIRST_LETTER_LINE = re.compile(r'^req-[0-9a-f]{8}$')
    return bool(FIRST_LETTER_LINE.fullmatch(str(line).strip()))


def record_sent_audit(conn, identity_id: str, sent: list[str], bounced: list[str]) -> None:
    """Record one audit row per message sent (or bounced) so daily limits and activity can be computed."""
    now = time.time()
    owner = conn.execute('SELECT user_id FROM identities WHERE id = ?', (identity_id,)).fetchone()
    user_id = owner['user_id'] if owner else None
    for line in sent:
        action = 'letter_sent' if _is_first_letter_result(line) else 'mail_sent'
        conn.execute('INSERT INTO audit_log(user_id, identity_id, action, detail, ip, created_at) VALUES(?,?,?,?,?,?)',
                     (user_id, identity_id, action, str(line)[:200], 'worker', now))
    for line in bounced:
        conn.execute('INSERT INTO audit_log(user_id, identity_id, action, detail, ip, created_at) VALUES(?,?,?,?,?,?)',
                     (user_id, identity_id, 'mail_bounced', str(line)[:200], 'worker', now))


def sent_today(conn, identity_id: str, since: float | None = None) -> int:
    """New first letters sent (or attempted, when they bounced) since UTC midnight, for the daily limit."""
    if since is None:
        now = time.time()
        since = now - (now % 86400)  # UTC midnight
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM audit_log WHERE identity_id = ? AND action IN ('letter_sent', 'mail_bounced') AND created_at >= ?",
        (identity_id, since),
    ).fetchone()
    return int(row['n'] or 0)


def op_inbox(identity_id: str, conn, box, *, limit_ai: int = 25) -> dict[str, Any]:
    """Read the mailbox (read-only) and let the engine process matching replies."""
    row, meta, _, imap_pw = _mailbox_context(conn, box, identity_id)
    with engine_ctx.engine_transaction(identity_id, commit_on_error=True) as state:
        person.need_profile(state)
        missing: list[str] = []
        with engine_ctx.capture_replies() as captured:
            found = inbound.inbox(state, password=imap_pw, missing=missing)
        try:
            inbound.set_aside(state, found)
        except Exception:
            pass
    return {'replies': found, 'missing': missing, 'captured': captured}


def op_read_reply(identity_id: str, ref: str | None, text: str, sender: str = '') -> dict[str, Any]:
    text = str(text or '')
    if not text.strip():
        raise ServiceError('Paste the reply text from the broker.')
    if len(text) > 200000:
        text = text[:200000]
    ref = str(ref or '').strip().lower() or None
    if ref and not engine_ctx.valid_ref(ref):
        raise ServiceError('A reference looks like req-1a2b3c4d. Leave it empty if the reply includes it.')
    with engine_ctx.engine_transaction(identity_id) as state:
        person.need_profile(state)
        result = replies.read_reply(state, ref, text, sender=str(sender or '').strip()[:200])
    return result


def op_form_demands_id(identity_id: str, ref: str) -> dict[str, Any]:
    with engine_ctx.engine_transaction(identity_id) as state:
        return tracker.form_demands_id(state, str(ref or '').strip())


def op_form_problem(identity_id: str, ref: str, reason: str) -> dict[str, Any]:
    with engine_ctx.engine_transaction(identity_id) as state:
        return tracker.form_problem(state, str(ref or '').strip(), str(reason or '').strip())


def op_check_form(identity_id: str, ref: str, url: str = '') -> dict[str, Any]:
    with engine_ctx.engine_transaction(identity_id) as state:
        return formcheck.form_check(state, str(ref or '').strip(), str(url or '').strip())


def op_apply_queued_text(identity_id: str, ref: str, label: str, subject: str, body: str) -> dict[str, Any]:
    """Replace the text of a queued email (first letter or follow-up) and rewrite its draft file."""
    ref = str(ref or '').strip().lower()
    label = str(label or '').strip()
    subject = ' '.join(str(subject or '').split())[:300]
    body = str(body or '').strip()
    if not ref or not label:
        raise ServiceError('Which email should be updated?')
    if not body:
        raise ServiceError('The new email text is empty.')
    with engine_ctx.engine_transaction(identity_id) as state:
        profile = person.need_profile(state)
        request = state['requests'].get(ref)
        if not request:
            raise ServiceError('That request no longer exists.')
        broker = state['brokers'].get(request['broker'])
        if not broker:
            raise ServiceError('That broker is no longer on the list.')
        if not subject:
            subject = request.get('subject') or ''
        if ref not in subject:
            raise ServiceError('The subject line must keep the request reference ' + ref + ' so replies can be matched.')
        if label == 'request':
            if request['state'] != 'draft' or request.get('via') == 'form' or request.get('sent_at'):
                raise ServiceError('This first letter is no longer waiting to be sent.')
            request['subject'], request['body'] = subject, body
            path = outbound.write_draft(person.for_broker(profile, broker), broker.get('email', ''), subject, body, ref, 'request')
            request['draft'] = path
            records.log(request, 'Letter text updated with AI before sending.')
        else:
            item = next((m for m in state.get('mail', []) if m['ref'] == ref and m['label'] == label), None)
            if not item:
                raise ServiceError('That queued email is no longer waiting to be sent.')
            item['subject'], item['body'] = subject, body
            if broker.get('email'):
                outbound.write_draft(person.for_broker(profile, broker), broker['email'], subject, body, ref, label)
            records.log(request, 'Queued email text updated with AI before sending.')
    return {'ref': ref, 'label': label, 'subject': subject, 'body': body}


# --------------------------------------------------------------------------------------------
# DB recording of reply results and AI suggestions
# --------------------------------------------------------------------------------------------

def record_reply_result(conn, user_id: int, identity_id: str, result: dict[str, Any]) -> None:
    try:
        conn.execute(
            'INSERT INTO reply_results(user_id, identity_id, ref, kind, meaning, answer, their_ref, created_at) VALUES(?,?,?,?,?,?,?,?)',
            (user_id, identity_id, str(result.get('ref', ''))[:40], str(result.get('kind', ''))[:40],
             str(result.get('meaning', ''))[:2000], json.dumps(result.get('answer'), ensure_ascii=False) if result.get('answer') else None,
             str(result.get('their_ref', ''))[:80], time.time()),
        )
    except Exception:
        pass


def recent_reply_results(conn, identity_id: str, limit: int = 30) -> list[dict[str, Any]]:
    rows = conn.execute('SELECT * FROM reply_results WHERE identity_id = ? ORDER BY id DESC LIMIT ?', (identity_id, limit)).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        try:
            item['answer'] = json.loads(item['answer']) if item['answer'] else None
        except ValueError:
            item['answer'] = None
        out.append(item)
    return out


# --------------------------------------------------------------------------------------------
# Views over engine state
# --------------------------------------------------------------------------------------------

def queued_items(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Everything waiting on the send page, with held-by-assistant markers."""
    try:
        items = records.unsent(state)
    except Exception:
        return []
    held = {}
    try:
        held = tracker.held(state)
    except Exception:
        pass
    out = []
    for item in items:
        broker = state['brokers'].get(state['requests'].get(item['ref'], {}).get('broker', ''), {})
        out.append({
            **item,
            'label_text': 'First letter' if item['label'] == 'request' else records.mail_label(item['label']).capitalize(),
            'held': item['ref'] in held,
            'broker_key': state['requests'].get(item['ref'], {}).get('broker', ''),
            'website': broker.get('website', ''),
            'rights_url': broker.get('rights_url', ''),
        })
    # Follow-ups first, then first letters, like the engine's send order.
    return sorted(out, key=lambda item: (item['label'] == 'request', item.get('broker', '').lower()))


def waiting_forms(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Form sheets waiting for the person, with everything needed to fill them in safely."""
    try:
        waiting = records.forms_waiting(state)
    except Exception:
        return []
    profile = state.get('profile') or {}
    out = []
    for request in waiting:
        broker = state['brokers'].get(request['broker'], {})
        try:
            link = formcheck.request_form(state, request)
        except Exception:
            link = ''
        try:
            note, hold = formcheck.saved_check(state, request)
        except Exception:
            note, hold = '', False
        regional = bool(broker.get('regional'))
        private = False
        try:
            private = regions.private_form(broker, request['broker'])
        except Exception:
            pass
        instructions = ''
        if regional:
            instructions = (broker.get('instructions') or {}).get('en', '')
        else:
            try:
                instructions = coverage.instructions(request['broker'])
            except Exception:
                instructions = ''
        enter = None
        if not hold:
            if private or regional and private:
                enter = {'note': 'Enter your details and any verification on the provider\'s own page.'}
            else:
                emails = person.lookup_emails(profile) if profile else []
                enter = {
                    'name': profile.get('name', ''),
                    'emails': emails,
                    **{key: profile.get(key, '') for key in ('city', 'region', 'country') if profile.get(key) and not regions.region(profile)},
                }
        out.append({
            'ref': request['ref'], 'broker': broker.get('name', request['broker']), 'broker_key': request['broker'],
            'email': broker.get('email', ''), 'website': broker.get('website', ''), 'link': link,
            'body': request.get('body', ''), 'subject': request.get('subject', ''),
            'note': note, 'hold_copy': hold, 'instructions': instructions, 'enter': enter,
            'regional': regional, 'reminded': bool(request.get('reminded')),
            'answers': list(request.get('answers') or []),
            'sent': bool(request.get('sent_at')),
        })
    return out


def request_detail(state: dict[str, Any], ref: str) -> dict[str, Any] | None:
    request = state.get('requests', {}).get(ref)
    if not request:
        return None
    labels = tracker.request_states(state)
    broker = state['brokers'].get(request['broker'], {})
    label = labels.get(ref, request.get('state', ''))
    queued = []
    try:
        for item in records.unsent(state):
            if item['ref'] == ref:
                queued.append({
                    'ref': ref, 'label': item['label'], 'subject': item['subject'], 'body': item['body'],
                    'to': item.get('to', ''), 'label_text': 'First letter' if item['label'] == 'request' else records.mail_label(item['label']).capitalize(),
                    'is_first': item['label'] == 'request',
                })
    except Exception:
        pass
    now = time.time()
    overdue = False
    try:
        overdue = bool(regions.allowed(state, request) and tracker.waiting_for_reply(request) and request.get('due_at') and request['due_at'] < now and not broker.get('left_out'))
    except Exception:
        pass
    try:
        form_link = formcheck.request_form(state, request) if records.form_waiting(request) else ''
    except Exception:
        form_link = ''
    form_note, form_hold = '', False
    if records.form_waiting(request):
        try:
            form_note, form_hold = formcheck.saved_check(state, request)
        except Exception:
            pass
    return {
        'ref': ref, 'broker': broker.get('name', request['broker']), 'broker_key': request['broker'],
        'broker_email': broker.get('email', ''), 'broker_website': broker.get('website', ''),
        'broker_rights_url': broker.get('rights_url', ''), 'state': request.get('state', ''),
        'label': label, 'bucket': stats.bucket_for_label(label), 'via': request.get('via', ''),
        'subject': request.get('subject', ''), 'body': request.get('body', ''),
        'law': request.get('law', ''), 'law_name': laws.LAW_NAME.get(request.get('law', ''), request.get('law', '')),
        'sent_at': request.get('sent_at') or 0, 'due_at': request.get('due_at') or 0,
        'overdue': overdue, 'reminded': bool(request.get('reminded')),
        'answered': bool(request.get('sent_at')) and request.get('state') in ('answered', 'suppressed') and bool(request.get('reminded')),
        'their_ref': request.get('their_ref', ''), 'answers': list(request.get('answers') or []),
        'log': list(request.get('log') or []), 'queued': queued, 'form_waiting': records.form_waiting(request),
        'form_link': form_link, 'form_note': form_note, 'form_hold': form_hold,
        'skipped': request['broker'] in set(state.get('skip', []) or []) or 'skipped by you' in label,
        'left_out': bool(broker.get('left_out')), 'sent_ids': list(request.get('sent_ids') or []),
        'form_blocked': request.get('state') == 'form_blocked',
    }


def request_rows(state: dict[str, Any], *, q: str = '', bucket: str = '', page: int = 1, size: int = 25,
                 sort: str = 'recent') -> dict[str, Any]:
    labels = tracker.request_states(state)
    brokers = state.get('brokers', {})
    mail_by_ref: dict[str, list[str]] = {}
    for item in state.get('mail', []) or []:
        mail_by_ref.setdefault(item['ref'], []).append(item.get('label', ''))
    now = time.time()
    want = ' '.join(str(q or '').split()).lower()
    rows = []
    for ref, request in state.get('requests', {}).items():
        broker = brokers.get(request['broker'], {})
        name = broker.get('name', request['broker'])
        if want and want not in name.lower() and want not in ref.lower() and want not in str(request.get('their_ref', '')).lower():
            continue
        label = labels.get(ref, request.get('state', ''))
        row_bucket = stats.bucket_for_label(label)
        if bucket and bucket != row_bucket:
            continue
        due = request.get('due_at') or 0
        try:
            overdue = bool(regions.allowed(state, request) and tracker.waiting_for_reply(request) and due and due < now and not broker.get('left_out'))
        except Exception:
            overdue = False
        log = request.get('log') or []
        rows.append({
            'ref': ref, 'broker': name, 'broker_key': request['broker'], 'email': broker.get('email', ''),
            'state': request.get('state', ''), 'label': label, 'bucket': row_bucket, 'via': request.get('via', ''),
            'sent_at': request.get('sent_at') or 0, 'due_at': due, 'overdue': overdue,
            'reminded': bool(request.get('reminded')), 'their_ref': request.get('their_ref', ''),
            'answers': list(request.get('answers') or []), 'queued': mail_by_ref.get(ref, []),
            'last_log': log[-1] if log else '', 'form_waiting': records.form_waiting(request),
            'skipped': request['broker'] in set(state.get('skip', []) or []),
        })
    if sort == 'name':
        rows.sort(key=lambda row: (row['broker'].lower(), row['ref']))
    elif sort == 'due':
        rows.sort(key=lambda row: (row['due_at'] or float('inf'), row['broker'].lower()))
    else:
        rows.sort(key=lambda row: (row['sent_at'] or 0, row['ref']), reverse=True)
    total = len(rows)
    pages = max(1, math.ceil(total / size)) if total else 1
    try:
        page = max(1, min(int(page or 1), pages))
    except (TypeError, ValueError):
        page = 1
    start = (page - 1) * size
    return {'rows': rows[start:start + size], 'total': total, 'pages': pages, 'page': page, 'size': size,
            'bucket': bucket, 'q': q, 'sort': sort}


def broker_rows(state: dict[str, Any], *, q: str = '', kind: str = '', way: str = '', registered: bool = False,
                status: str = '', page: int = 1, size: int = 25) -> dict[str, Any]:
    """The broker browser: available entries with request status and whether a new letter may be written."""
    try:
        kind = kinds.chosen(kind)
    except engine_errors.Oops as problem:
        raise ServiceError(str(problem)) from problem
    if way and way not in kinds.OPTOUTS:
        raise ServiceError('Choose a valid contact method.')
    skipped = set(state.get('skip', []) or [])
    want = ' '.join(str(q or '').split()).lower()
    known = roster.registered_keys(state)
    letters_by_broker: dict[str, list[dict[str, Any]]] = {}
    for request in sorted(state.get('requests', {}).values(), key=lambda r: r.get('sent_at') or 0):
        letters_by_broker.setdefault(request['broker'], []).append(request)
    only_registered = bool(state.get('registered'))
    business_on = bool(state.get('business'))
    apps_off = roster.apps_avoided(state)
    try:
        available = regions.available(state)
    except Exception:
        available = {}
    rows = []
    for key, broker in available.items():
        name = broker.get('name', key)
        if want and not regions.contains(broker, want):
            continue
        kind_value = kinds.kind(key, broker)
        if kind and kind_value != kind:
            continue
        ways = kinds.optout(key, broker)
        if way and way not in ways:
            continue
        if registered and key not in known:
            continue
        asked = letters_by_broker.get(key, [])
        if any(not r.get('sent_at') and r.get('state') == 'draft' and r.get('via') == 'form' for r in asked):
            ask_state = 'form sheet written, not submitted'
        elif any(not r.get('sent_at') and r.get('state') == 'draft' for r in asked):
            ask_state = 'letter written, not sent'
        elif any(r.get('sent_at') or r.get('state') != 'draft' for r in asked):
            ask_state = 'already asked'
        else:
            ask_state = ''
        if key in skipped:
            row_status, status_key = 'skipped by you', 'skipped'
        elif ask_state:
            row_status, status_key = ask_state, 'asked'
        elif broker.get('mode') == 'manual':
            row_status, status_key = 'do it yourself — no request is sent', 'manual'
        elif key.startswith('tel-'):
            row_status, status_key = 'phone company — marked as yours only after you confirm it', 'tel'
        elif key.startswith('app-'):
            row_status, status_key = ('app emails are off for this identity' if apps_off else 'platform — written to only when you choose it'), 'app'
        elif (only_registered or registered) and key not in known:
            row_status, status_key = 'not on a government registry', 'registry'
        elif broker.get('business') and not business_on:
            row_status, status_key = 'sells work contacts — off for this identity', 'business'
        else:
            row_status, status_key = 'ready to contact', 'ready'
        can_write = status_key == 'ready' and not ask_state and key not in skipped
        if key.startswith('tel-') or broker.get('mode') == 'manual':
            can_write = False
        if apps_off and key.startswith('app-'):
            can_write = False
        if want and key.startswith('app-') and not apps_off and not ask_state and key not in skipped:
            # A platform can be named explicitly; the engine accepts it when matched by name.
            row_status, status_key, can_write = 'platform — written to only when you choose it', 'app', True
        if (broker.get('business') and not business_on and want == name.lower() and not ask_state
                and not key.startswith('tel-') and not (apps_off and key.startswith('app-'))):
            row_status, status_key, can_write = 'work-contact seller — chosen by name', 'business', True
        if status and status_key != status:
            continue
        rows.append({
            'key': key, 'name': name, 'email': broker.get('email', ''), 'website': broker.get('website', ''),
            'rights_url': broker.get('rights_url', ''), 'source': broker.get('source', ''),
            'registered': key in known, 'type': kind_value, 'type_label': kinds.TYPES.get(kind_value, kind_value),
            'optout': ways, 'optout_labels': [kinds.OPTOUTS[w] for w in ways],
            'status': row_status, 'status_key': status_key, 'can_write': can_write,
            'letters': [{'ref': r['ref'], 'state': r.get('state', ''), 'sent': bool(r.get('sent_at')),
                         'date': clock.day(r['sent_at']) if r.get('sent_at') else '', 'their_ref': r.get('their_ref', '')} for r in asked],
            'has_email': bool(broker.get('email')), 'regional': bool(broker.get('regional')),
            'business': bool(broker.get('business')), 'mode': broker.get('mode', ''),
        })
    rows.sort(key=lambda row: row['name'].lower())
    total = len(rows)
    pages = max(1, math.ceil(total / size)) if total else 1
    try:
        page = max(1, min(int(page or 1), pages))
    except (TypeError, ValueError):
        page = 1
    start = (page - 1) * size
    self_service = []
    profile = state.get('profile') or {}
    if profile.get('place') in regions.PLACES:
        try:
            self_service = [dict(row, type=kinds.kind('', dict(row, regional=True)), optout=['device']) for row in regions.manual(profile['place'], want)]
        except Exception:
            self_service = []
    return {'rows': rows[start:start + size], 'total': total, 'pages': pages, 'page': page, 'size': size,
            'q': q, 'kind': kind, 'way': way, 'registered': registered, 'status': status,
            'self_service': self_service[:25]}


def attention_items(state: dict[str, Any], limit: int = 6) -> dict[str, Any]:
    """What needs the person right now, for the identity dashboard."""
    labels = tracker.request_states(state)
    brokers = state.get('brokers', {})
    now = time.time()
    forms = waiting_forms(state)
    queued = queued_items(state)
    overdue = []
    for ref, request in state.get('requests', {}).items():
        broker = brokers.get(request['broker'], {})
        try:
            if (regions.allowed(state, request) and tracker.waiting_for_reply(request) and request.get('due_at')
                    and request['due_at'] < now and not broker.get('left_out')):
                overdue.append({'ref': ref, 'broker': broker.get('name', request['broker']), 'due_at': request['due_at'],
                                'days': int((now - request['due_at']) / 86400) + 1})
        except Exception:
            continue
    overdue.sort(key=lambda item: item['due_at'])
    complaints = stats.upcoming_chase(state).get('complaints', [])
    blocked = [{'ref': ref, 'broker': brokers.get(r['broker'], {}).get('name', r['broker']), 'label': labels.get(ref, '')}
               for ref, r in state.get('requests', {}).items() if r.get('state') in ('form_blocked', 'id_wall', 'form_followup', 'bounced')]
    return {
        'forms': forms[:limit], 'forms_count': len(forms),
        'queued': queued[:limit], 'queued_count': len(queued),
        'overdue': overdue[:limit], 'overdue_count': len(overdue),
        'complaints': complaints[:limit], 'complaints_count': len(complaints),
        'blocked': blocked[:limit],
    }


def local_steps(state: dict[str, Any]) -> list[str]:
    try:
        if not state.get('profile'):
            return []
        return person.more(state)
    except Exception:
        return []


def identity_summary(conn, identity: dict[str, Any]) -> dict[str, Any]:
    """One identity with its engine stats and app settings, for dashboards and switchers."""
    state, problem = read_state(identity['id'])
    box = mailbox.get_mailbox(conn, identity['id'])
    item = {
        'id': identity['id'], 'label': identity['label'], 'color': identity['color'], 'notes': identity.get('notes', ''),
        'paused': bool(identity.get('paused')), 'auto_send': bool(identity.get('auto_send')), 'ai_mode': identity.get('ai_mode', 'suggest'),
        'daily_send_limit': identity.get('daily_send_limit', 20), 'created_at': identity.get('created_at'),
        'has_mailbox': bool(box), 'mailbox_email': box['email'] if box else '',
        'error': problem or '', 'state': state,
        'stats': None, 'profile': {},
    }
    if state is not None:
        try:
            item['stats'] = stats.identity_stats(state)
        except Exception as exc:  # a damaged or unusual state must not break the dashboard
            item['error'] = 'Could not compute statistics: ' + (str(exc) or type(exc).__name__)
        item['profile'] = dict(state.get('profile') or {})
        if not item['profile']:
            item['error'] = item['error'] or 'Profile not set up yet.'
    return item
