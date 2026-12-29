"""AI-assisted reply triage and drafting.

The deterministic engine stays the source of truth.  AI is used in three tightly-scoped ways:

* For replies the engine labels ``unclear``: classify the reply and propose a short ``teach`` phrase.
  In ``auto`` mode (and only there) a confident suggestion is applied after validation: the phrase must
  pass the engine's own rule check, and the engine must actually re-read this reply as the proposed kind.
* For replies that need an answer: rewrite the engine's reviewed standard draft, keeping its demands
  and reference.  Output must pass ``ai.clean_draft`` (no ID documents, SSNs, links, placeholders).
* In ``auto`` mode, valid AI drafts replace the queued email text, and—only when the identity also has
  automatic sending enabled—those follow-up answers may be sent immediately.  New first letters are
  never sent by the AI path.

Everything is logged (``ai_runs``, ``ai_suggestions`` and the identity's audit trail).
"""

from __future__ import annotations

import json
import time
from typing import Any

from . import ai, audit, mailbox, services
from .vendor.fuck_data_brokers import laws, replies

AUTO_CONFIDENCE = 0.8


# ---------------------------------------------------------------------------------------------
# Suggestion records
# ---------------------------------------------------------------------------------------------

def _insert_suggestion(conn, identity: dict[str, Any], **fields: Any) -> int:
    now = time.time()
    cur = conn.execute(
        'INSERT INTO ai_suggestions(user_id, identity_id, ref, label, broker_name, reply_text, sender, kind, confidence, '
        'summary, teach_phrase, draft_subject, draft_body, needs_reply, status, engine_result, created_at, updated_at) '
        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (
            identity['user_id'], identity['id'], str(fields.get('ref') or '')[:40], str(fields.get('label') or '')[:60],
            str(fields.get('broker_name') or '')[:200], str(fields.get('reply_text') or '')[:20000],
            str(fields.get('sender') or '')[:200], str(fields.get('kind') or '')[:40], float(fields.get('confidence') or 0),
            str(fields.get('summary') or '')[:1000], str(fields.get('teach_phrase') or '')[:200],
            str(fields.get('draft_subject') or '')[:300], str(fields.get('draft_body') or '')[:8000],
            1 if fields.get('needs_reply') else 0, str(fields.get('status') or 'pending'),
            json.dumps(fields['engine_result'], ensure_ascii=False, default=str) if fields.get('engine_result') else None,
            now, now,
        ),
    )
    return int(cur.lastrowid)


def _update_suggestion(conn, suggestion_id: int, **fields: Any) -> None:
    if not fields:
        return
    if 'engine_result' in fields and fields['engine_result'] is not None:
        fields['engine_result'] = json.dumps(fields['engine_result'], ensure_ascii=False, default=str)
    fields['updated_at'] = time.time()
    columns = ', '.join(key + ' = ?' for key in fields)
    conn.execute('UPDATE ai_suggestions SET ' + columns + ' WHERE id = ?', list(fields.values()) + [suggestion_id])


def get_suggestion(conn, suggestion_id: int, user_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        'SELECT s.*, i.label AS identity_label, i.color AS identity_color FROM ai_suggestions s '
        'LEFT JOIN identities i ON i.id = s.identity_id WHERE s.id = ? AND s.user_id = ?',
        (suggestion_id, user_id)).fetchone()
    if not row:
        return None
    item = dict(row)
    try:
        item['engine_result'] = json.loads(item['engine_result']) if item.get('engine_result') else None
    except (TypeError, ValueError):
        item['engine_result'] = None
    return item


def list_suggestions(conn, user_id: int, *, identity_id: str | None = None, ref: str | None = None,
                     status: str = '', limit: int = 60) -> list[dict[str, Any]]:
    where = ['s.user_id = ?']
    params: list[Any] = [user_id]
    if identity_id:
        where.append('s.identity_id = ?')
        params.append(identity_id)
    if ref:
        where.append('s.ref = ?')
        params.append(ref)
    if status:
        where.append('s.status = ?')
        params.append(status)
    rows = conn.execute(
        'SELECT s.*, i.label AS identity_label, i.color AS identity_color FROM ai_suggestions s '
        'LEFT JOIN identities i ON i.id = s.identity_id WHERE ' + ' AND '.join(where) +
        ' ORDER BY s.id DESC LIMIT ?', params + [max(1, min(int(limit), 200))]).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        try:
            item['engine_result'] = json.loads(item['engine_result']) if item.get('engine_result') else None
        except (TypeError, ValueError):
            item['engine_result'] = None
        out.append(item)
    return out


def pending_suggestion_count(conn, user_id: int, identity_id: str | None = None) -> int:
    if identity_id:
        row = conn.execute("SELECT COUNT(*) AS n FROM ai_suggestions WHERE user_id = ? AND identity_id = ? AND status = 'pending'",
                           (user_id, identity_id)).fetchone()
    else:
        row = conn.execute("SELECT COUNT(*) AS n FROM ai_suggestions WHERE user_id = ? AND status = 'pending'", (user_id,)).fetchone()
    return int(row['n'] or 0)


def dismiss_suggestion(conn, user_id: int, suggestion_id: int) -> bool:
    row = conn.execute("SELECT id FROM ai_suggestions WHERE id = ? AND user_id = ? AND status = 'pending'", (suggestion_id, user_id)).fetchone()
    if not row:
        return False
    _update_suggestion(conn, suggestion_id, status='dismissed')
    return True


# ---------------------------------------------------------------------------------------------
# Applying suggestions
# ---------------------------------------------------------------------------------------------

def _apply_teach(conn, box, identity: dict[str, Any], suggestion: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Teach the engine the stored phrase if it truly makes this reply read as the stored kind."""
    kind = str(suggestion.get('kind') or '').strip().lower()
    phrase = str(suggestion.get('teach_phrase') or '').strip()
    text = str(suggestion.get('reply_text') or '')
    ref = str(suggestion.get('ref') or '')
    if kind in ('', 'unclear') or not phrase:
        return False, {'error': 'This suggestion has no classification phrase to teach.'}
    try:
        result = services.op_teach_and_reread(identity['id'], ref, text, kind, phrase, sender=str(suggestion.get('sender') or ''))
    except services.ServiceError as problem:
        return False, {'error': str(problem)}
    except Exception as problem:
        return False, {'error': 'The engine could not re-read this reply: ' + (str(problem) or type(problem).__name__)[:200]}
    try:
        services.record_reply_result(conn, identity['user_id'], identity['id'], result)
    except Exception:
        pass
    return True, result


def _apply_draft(conn, box, identity: dict[str, Any], suggestion: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    label = str(suggestion.get('label') or '')
    subject = str(suggestion.get('draft_subject') or '')
    body = str(suggestion.get('draft_body') or '')
    if not label or not body:
        return False, {'error': 'This suggestion has no draft to apply.'}
    # Re-check the draft at apply time: it may have come from a different model version or been edited.
    if not ai.clean_draft(body, suggestion.get('ref', '')):
        return False, {'error': 'The draft did not pass the safety check and was not applied.'}
    try:
        result = services.op_apply_queued_text(identity['id'], suggestion.get('ref', ''), label, subject, body)
    except services.ServiceError as problem:
        return False, {'error': str(problem)}
    except Exception as problem:
        return False, {'error': 'The draft could not be applied: ' + (str(problem) or type(problem).__name__)[:200]}
    return True, result


def _auto_send_followups(conn, box, identity: dict[str, Any], result: dict[str, Any]) -> None:
    """Send queued follow-up answers only (never new first letters), within the daily limit."""
    if not identity.get('auto_send') or identity.get('ai_mode') != 'auto':
        return
    if not mailbox.get_mailbox(conn, identity['id']):
        result.setdefault('notes', []).append('AI auto-send skipped: no mailbox is configured.')
        return
    remaining = int(identity.get('daily_send_limit') or 20) - services.sent_today(conn, identity['id'])
    if remaining <= 0:
        result.setdefault('notes', []).append('AI auto-send skipped: the daily send limit is reached.')
        return
    try:
        outcome = services.op_send(identity['id'], conn, box, limit=min(remaining, 20), followups_only=True)
    except Exception as problem:
        result.setdefault('notes', []).append('AI auto-send failed: ' + (str(problem) or type(problem).__name__)[:200])
        return
    services.record_sent_audit(conn, identity['id'], outcome.get('sent', []), outcome.get('bounced', []))
    result['sent'] = outcome.get('sent', [])
    result['refused'] = outcome.get('refused', [])
    result['bounced'] = outcome.get('bounced', [])
    if outcome.get('sent') or outcome.get('bounced'):
        audit.log_action(conn, identity['user_id'], 'ai_auto_send',
                         'sent ' + str(len(outcome.get('sent', []))) + ' follow-up(s)', identity_id=identity['id'], ip='worker')
        result['notes'] = list(result.get('notes') or []) + [
            'AI auto-send sent ' + str(len(outcome.get('sent', []))) + ' follow-up answer(s).'
        ]


def apply_suggestion(conn, box, identity: dict[str, Any], suggestion_id: int, *, auto_send: bool = False) -> dict[str, Any]:
    """Apply one pending suggestion: teach the phrase and/or apply the AI draft."""
    row = conn.execute('SELECT * FROM ai_suggestions WHERE id = ? AND identity_id = ?', (suggestion_id, identity['id'])).fetchone()
    if not row:
        raise services.ServiceError('That suggestion does not exist.')
    suggestion = dict(row)
    if suggestion['status'] != 'pending':
        raise services.ServiceError('That suggestion was already ' + str(suggestion['status']) + '.')
    outcome: dict[str, Any] = {'applied': False, 'notes': []}
    engine_result = None
    teach_ok = False
    if suggestion.get('teach_phrase') and suggestion.get('kind') not in ('', 'unclear'):
        ok, payload = _apply_teach(conn, box, identity, suggestion)
        if not ok:
            raise services.ServiceError(payload.get('error') or 'The phrase could not be applied.')
        teach_ok = True
        engine_result = payload
        outcome['applied'] = True
        outcome['engine_result'] = payload
        # After re-reading, a draft may now be appropriate; keep the stored draft if there is one.
    if suggestion.get('draft_body') and suggestion.get('label'):
        ok, payload = _apply_draft(conn, box, identity, suggestion)
        if not ok:
            if teach_ok:
                # The teaching part is already saved; record it and report the draft problem.
                _update_suggestion(conn, suggestion_id, status='applied', engine_result=engine_result)
                outcome['notes'].append(payload.get('error', 'The draft could not be applied.'))
                return outcome
            raise services.ServiceError(payload.get('error') or 'The draft could not be applied.')
        outcome['applied'] = True
        outcome['draft'] = payload
    if not outcome['applied']:
        raise services.ServiceError('That suggestion has nothing to apply.')
    _update_suggestion(conn, suggestion_id, status='applied', engine_result=engine_result)
    # Teach-only suggestions can unblock an answer that was queued by the re-read; draft it if in auto mode.
    if teach_ok and identity.get('ai_mode') in ('draft', 'auto') and engine_result and engine_result.get('answer'):
        made = _draft_for_answer(conn, box, identity, engine_result['answer'], suggestion.get('ref', ''),
                                 suggestion.get('reply_text', ''), suggestion.get('sender', ''),
                                 suggestion.get('broker_name', ''), suggestion_id=suggestion_id, auto=True)
        if made.get('draft_applied'):
            outcome['applied'] = True
    if auto_send:
        _auto_send_followups(conn, box, identity, outcome)
    audit.log_action(conn, identity['user_id'], 'ai_suggestion_applied',
                     (suggestion.get('kind') or '') + (' / draft' if suggestion.get('draft_body') else ' / teach'),
                     identity_id=identity['id'])
    return outcome


def _answer_label(answer: dict[str, Any]) -> str:
    kind = str(answer.get('kind') or '')
    if kind == 'request':
        return 'request'
    if kind == 'partial':
        return 'answer-partial'
    if kind == 'final_notice':
        return 'final-notice'
    return 'answer-' + kind


def _draft_for_answer(
    conn, box, identity: dict[str, Any], answer: dict[str, Any], ref: str, reply_text: str, sender: str,
    broker_name: str, *, suggestion_id: int | None = None, auto: bool = False,
    instruction: str = '',
) -> dict[str, Any]:
    """Ask the AI to improve a standard answer draft and (in auto mode) apply it to the queue."""
    outcome: dict[str, Any] = {'draft_ready': False, 'draft_applied': False}
    config = ai.load_settings(conn, identity['user_id'], box)
    problem = ai.config_problem(config)
    if problem:
        outcome['skipped'] = problem
        return outcome
    state, _ = services.read_state(identity['id'])
    if state is None:
        outcome['error'] = 'The identity records cannot be read.'
        return outcome
    request = (state.get('requests') or {}).get(ref) or {}
    broker_key = request.get('broker', '')
    broker = (state.get('brokers') or {}).get(broker_key) or {}
    name = broker.get('name') or broker_name or broker_key
    profile = state.get('profile') or {}
    law_name = laws.LAW_NAME.get(request.get('law', ''), request.get('law', ''))
    answer_kind = str(answer.get('kind') or '')
    classification = 'final_notice' if answer_kind == 'final_notice' else answer_kind
    meaning = replies.MEANING.get(classification, '')
    if classification == 'final_notice':
        meaning = 'The broker refused twice or ignored the earlier answer; a final notice is prepared before a complaint to the regulator.'
    elif classification == 'partial':
        meaning = 'The broker only partly answered (named only some details or searched by one email); a follow-up asks about the rest.'
    label = _answer_label(answer)
    standard_subject = str(answer.get('subject') or '')
    standard_body = str(answer.get('body') or '')
    started = time.time()
    try:
        draft = ai.draft_reply(
            config, broker=name, ref=ref, profile=profile, law_name=law_name, reply_text=reply_text or '',
            classification=classification, meaning=meaning, standard_subject=standard_subject,
            standard_body=standard_body, instruction=instruction,
        )
    except ai.AIError as problem:
        ai.record_run(conn, user_id=identity['user_id'], identity_id=identity['id'], task='draft_reply',
                      model=config.get('model', ''), status='error', latency_ms=int((time.time() - started) * 1000),
                      error=str(problem))
        outcome['error'] = str(problem)
        return outcome
    except Exception as problem:
        ai.record_run(conn, user_id=identity['user_id'], identity_id=identity['id'], task='draft_reply',
                      model=config.get('model', ''), status='error', latency_ms=int((time.time() - started) * 1000),
                      error=str(problem))
        outcome['error'] = 'The AI draft failed: ' + (str(problem) or type(problem).__name__)[:200]
        return outcome
    ai.record_run(conn, user_id=identity['user_id'], identity_id=identity['id'], task='draft_reply',
                  model=draft.get('model') or config.get('model', ''), status='ok',
                  prompt_tokens=draft.get('prompt_tokens', 0), completion_tokens=draft.get('completion_tokens', 0),
                  latency_ms=int((time.time() - started) * 1000))
    if not draft.get('body'):
        outcome['error'] = 'The AI draft was rejected by the safety check (it may have offered ID, links, or placeholders).'
        ai.record_run(conn, user_id=identity['user_id'], identity_id=identity['id'], task='draft_reply_safety',
                      model=draft.get('model') or config.get('model', ''), status='rejected', latency_ms=0,
                      error='Draft failed clean_draft')
        return outcome
    outcome.update({'draft_ready': True, 'subject': draft['subject'], 'body': draft['body'], 'notes': draft.get('notes', '')})
    if suggestion_id:
        _update_suggestion(conn, suggestion_id, draft_subject=draft['subject'], draft_body=draft['body'], label=label)
    else:
        suggestion_id = _insert_suggestion(
            conn, identity, ref=ref, label=label, broker_name=name, reply_text=reply_text or '', sender=sender,
            kind=classification, confidence=1.0, summary='AI draft for the standard answer.', teach_phrase='',
            draft_subject=draft['subject'], draft_body=draft['body'], needs_reply=True, status='pending',
        )
        outcome['suggestion_id'] = suggestion_id
    if auto and identity.get('ai_mode') == 'auto':
        row = conn.execute('SELECT * FROM ai_suggestions WHERE id = ?', (suggestion_id,)).fetchone()
        if row and row['status'] == 'pending':
            ok, payload = _apply_draft(conn, box, identity, dict(row))
            if ok:
                _update_suggestion(conn, suggestion_id, status='applied')
                outcome['draft_applied'] = True
                outcome['draft'] = payload
            else:
                outcome['error'] = payload.get('error', 'The draft could not be applied.')
    return outcome


def generate_draft(conn, box, identity: dict[str, Any], ref: str, label: str, *, instruction: str = '') -> dict[str, Any]:
    """Create an AI draft suggestion for a queued follow-up email (on demand from the UI)."""
    if str(identity.get('ai_mode') or 'suggest') == 'off':
        raise services.ServiceError('AI is turned off for this identity.')
    config = ai.load_settings(conn, identity['user_id'], box)
    problem = ai.config_problem(config)
    if problem:
        raise services.ServiceError(problem)
    state, error = services.read_state(identity['id'])
    if state is None:
        raise services.ServiceError('The identity records cannot be read: ' + (error or 'unknown problem'))
    request = (state.get('requests') or {}).get(ref)
    if not request:
        raise services.ServiceError('That request no longer exists.')
    item = next((m for m in state.get('mail', []) if m['ref'] == ref and m['label'] == label), None)
    if not item:
        # A first letter still waiting to go can be rewritten too.
        if label == 'request' and request.get('state') == 'draft' and request.get('via') != 'form':
            item = {'ref': ref, 'label': 'request', 'subject': request.get('subject', ''), 'body': request.get('body', '')}
        else:
            raise services.ServiceError('That email is no longer waiting to be sent.')
    broker = (state.get('brokers') or {}).get(request.get('broker', '')) or {}
    answer = {'kind': label[len('answer-'):] if label.startswith('answer-') else label,
              'subject': item.get('subject', ''), 'body': item.get('body', '')}
    made = _draft_for_answer(conn, box, identity, answer, ref, instruction=instruction, reply_text='',
                             sender='', broker_name=broker.get('name', ''), suggestion_id=None, auto=False)
    if not made.get('draft_ready'):
        raise services.ServiceError(made.get('error') or made.get('skipped') or 'No AI draft was produced.')
    return made


# ---------------------------------------------------------------------------------------------
# Processing engine reads
# ---------------------------------------------------------------------------------------------

def analyze_capture(conn, box, identity: dict[str, Any], captured: list[dict[str, Any]]) -> dict[str, Any]:
    """AI pass over replies the engine just read.

    ``captured`` items are ``{'ref', 'text', 'sender', 'result'}`` as collected by
    ``engine_ctx.capture_replies``.
    """
    summary: dict[str, Any] = {'enabled': False, 'processed': 0, 'classifications': [], 'drafts': [], 'sent': [], 'notes': []}
    if not captured:
        return summary
    mode = str(identity.get('ai_mode') or 'suggest')
    if mode == 'off':
        summary['notes'].append('AI is turned off for this identity.')
        return summary
    config = ai.load_settings(conn, identity['user_id'], box)
    problem = ai.config_problem(config)
    if problem:
        summary['notes'].append(problem)
        return summary
    summary['enabled'] = True
    state, _ = services.read_state(identity['id'])
    profile = (state or {}).get('profile') or {}
    brokers = (state or {}).get('brokers') or {}
    requests = (state or {}).get('requests') or {}
    changed = False
    for item in captured:
        ref = str(item.get('ref') or '')
        text = str(item.get('text') or '')
        sender = str(item.get('sender') or '')
        result = dict(item.get('result') or {})
        request = requests.get(ref) or {}
        broker = brokers.get(request.get('broker', '')) or {}
        name = broker.get('name') or result.get('broker') or ''
        kind = str(result.get('kind') or '')
        summary['processed'] += 1
        row_id: int | None = None
        if kind == 'unclear':
            started = time.time()
            try:
                triaged = ai.classify_reply(config, reply_text=text, broker=name, ref=ref, profile=profile,
                                            timeout=conn_app_timeout(conn))
            except ai.AIError as exc:
                ai.record_run(conn, user_id=identity['user_id'], identity_id=identity['id'], task='classify_reply',
                              model=config.get('model', ''), status='error', latency_ms=int((time.time() - started) * 1000),
                              error=str(exc))
                summary['notes'].append('AI classification failed for ' + ref + ': ' + str(exc)[:160])
                continue
            except Exception as exc:
                ai.record_run(conn, user_id=identity['user_id'], identity_id=identity['id'], task='classify_reply',
                              model=config.get('model', ''), status='error', latency_ms=int((time.time() - started) * 1000),
                              error=str(exc))
                summary['notes'].append('AI classification failed for ' + ref + ': ' + (str(exc) or type(exc).__name__)[:160])
                continue
            ai.record_run(conn, user_id=identity['user_id'], identity_id=identity['id'], task='classify_reply',
                          model=triaged.get('model') or config.get('model', ''), status='ok',
                          prompt_tokens=triaged.get('prompt_tokens', 0), completion_tokens=triaged.get('completion_tokens', 0),
                          latency_ms=int((time.time() - started) * 1000))
            row_id = _insert_suggestion(
                conn, identity, ref=ref, label='', broker_name=name, reply_text=text, sender=sender,
                kind=triaged['kind'], confidence=triaged['confidence'], summary=triaged['summary'],
                teach_phrase=triaged['teach_phrase'], draft_subject='', draft_body='', needs_reply=triaged['needs_reply'],
                status='pending', engine_result=result,
            )
            summary['classifications'].append({
                'ref': ref, 'suggestion_id': row_id, 'kind': triaged['kind'], 'confidence': triaged['confidence'],
                'summary': triaged['summary'], 'teach_phrase': triaged['teach_phrase'],
            })
            if (mode == 'auto' and triaged['kind'] != 'unclear' and triaged['confidence'] >= AUTO_CONFIDENCE
                    and triaged['teach_phrase']):
                row = conn.execute('SELECT * FROM ai_suggestions WHERE id = ?', (row_id,)).fetchone()
                ok, payload = _apply_teach(conn, box, identity, dict(row))
                if ok:
                    _update_suggestion(conn, row_id, status='applied', engine_result=payload)
                    result = payload
                    kind = str(result.get('kind') or '')
                    item['result'] = result
                    changed = True
                    summary['notes'].append('Applied AI classification ' + triaged['kind'] + ' to ' + ref + '.')
                else:
                    summary['notes'].append('AI classification for ' + ref + ' was not applied: ' + payload.get('error', '')[:160])
        answer = result.get('answer')
        if isinstance(answer, dict) and answer.get('body') and mode in ('draft', 'auto'):
            made = _draft_for_answer(
                conn, box, identity, answer, ref, text, sender, name,
                suggestion_id=row_id if (row_id and kind != 'unclear') else None, auto=(mode == 'auto'),
            )
            if made.get('draft_ready'):
                summary['drafts'].append({'ref': ref, 'label': _answer_label(answer), 'subject': made['subject'],
                                          'applied': bool(made.get('draft_applied')), 'suggestion_id': made.get('suggestion_id')})
                if made.get('draft_applied'):
                    changed = True
                if made.get('error'):
                    summary['notes'].append(made['error'][:200])
            elif made.get('error'):
                summary['notes'].append(made['error'][:200])
    if changed and mode == 'auto':
        _auto_send_followups(conn, box, identity, summary)
    return summary


def conn_app_timeout(conn) -> int:
    """AI timeout from app config when available, else 45 seconds."""
    try:
        from flask import current_app

        return int(current_app.config.get('AI_TIMEOUT', 45))
    except Exception:
        return 45


def analyze_pasted(conn, box, identity: dict[str, Any], ref: str | None, text: str, sender: str = '') -> dict[str, Any]:
    """Engine-read one pasted reply, then run the AI pass over it."""
    result = services.op_read_reply(identity['id'], ref, text, sender)
    services.record_reply_result(conn, identity['user_id'], identity['id'], result)
    capture = [{'ref': result.get('ref') or ref or '', 'text': text, 'sender': sender, 'result': result}]
    ai_summary = analyze_capture(conn, box, identity, capture)
    return {'result': result, 'ai': ai_summary}
