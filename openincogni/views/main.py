"""Main app pages: dashboard, identities, brokers, requests, send queue, forms and replies."""

from __future__ import annotations

import math
import time
from typing import Any

from flask import (
    Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for,
)

from .. import audit, auth, db, engine_ctx, jobs, mailbox, services, stats, triage
from ..security import safe_next_url
from ..vendor.fuck_data_brokers import addresses, laws, regions, roster, tracker, kinds as engine_kinds
from .common import flash_problem, get_owned_identity, truthy

main_bp = Blueprint('views', __name__)

PLACES = [(key, value[0]) for key, value in laws.PLACES.items()]


def _box():
    return current_app.extensions['openincogni']['secret_box']


def _profile_form(state: dict[str, Any] | None) -> dict[str, Any]:
    profile = dict((state or {}).get('profile') or {})
    return {
        'name': profile.get('name', ''), 'email': profile.get('email', ''), 'city': profile.get('city', ''),
        'region': profile.get('region', ''), 'country': profile.get('country', ''), 'place': profile.get('place', ''),
        'email2': ', '.join(profile.get('email2') or []) if isinstance(profile.get('email2'), list) else profile.get('email2', ''),
        'reply_only': bool(profile.get('reply_only')), 'alias_domain': profile.get('alias_domain', ''),
        'own_domain': profile.get('own_domain', ''), 'language': profile.get('language', ''),
    }


def _profile_data(form) -> dict[str, Any]:
    return {key: form.get(key, '') for key in (
        'name', 'email', 'city', 'region', 'country', 'place', 'email2', 'alias_domain', 'own_domain')} | {
        'reply_only': truthy(form.get('reply_only')),
    }


# ---------------------------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------------------------

@main_bp.route('/app')
@auth.login_required
def dashboard():
    conn = db.get_db()
    identities = services.list_identities(conn, g.user['id'])
    summaries = [services.identity_summary(conn, item) for item in identities]
    stats_list = [item['stats'] for item in summaries if item.get('stats')]
    totals = stats.aggregate(stats_list) if stats_list else None
    for summary in summaries:
        summary['attention'] = None
        if summary.get('state'):
            summary['attention'] = services.attention_items(summary['state'], limit=3)
    active = jobs.active_jobs(conn, g.user['id'])
    upcoming = conn.execute(
        'SELECT s.*, i.label AS identity_label, i.color AS identity_color FROM schedules s '
        'JOIN identities i ON i.id = s.identity_id WHERE s.user_id = ? AND s.enabled = 1 '
        'ORDER BY s.next_run_at IS NULL, s.next_run_at LIMIT 5', (g.user['id'],)).fetchall()
    upcoming = [dict(row) for row in upcoming]
    activity = audit.recent_activity(conn, g.user['id'], 10)
    ai_cfg = _ai_enabled(conn)
    return render_template(
        'dashboard.html', page='dashboard', identities=summaries, totals=totals, active_jobs=active,
        upcoming_schedules=upcoming, activity=activity, ai_enabled=ai_cfg, bucket_meta=stats.BUCKET_META,
    )


def _ai_enabled(conn) -> bool:
    from .. import ai

    try:
        return not ai.config_problem(ai.load_settings(conn, g.user['id'], _box()))
    except Exception:
        return False


@main_bp.route('/identities/new', methods=['GET', 'POST'])
@auth.login_required
def identity_new():
    form: dict[str, Any] = {'timezone': g.user.get('timezone') or 'UTC', 'color': services.DEFAULT_COLOR}
    if request.method == 'POST':
        form = dict(request.form)
        timezone = str(form.get('timezone') or 'UTC').strip()
        label = ' '.join(str(form.get('label') or '').split())
        errors: list[str] = []
        if not label:
            errors.append('Give this identity a name, for example "Alex — personal".')
        try:
            from .. import cron

            cron.timezone(timezone)
        except Exception:
            errors.append('Choose a valid timezone.')
        if not str(form.get('name') or '').strip() or not str(form.get('email') or '').strip():
            errors.append('The profile needs at least a name and an email address.')
        if errors:
            for error in errors:
                flash(error, 'error')
            return render_template('identity/new.html', form=form, places=PLACES, palette=services.PALETTE), 400
        data = dict(form)
        data.update({'label': label, 'timezone': timezone, 'color': str(form.get('color') or services.DEFAULT_COLOR)})
        data.update(_profile_data(form))
        conn = db.get_db()
        try:
            identity_id = services.create_identity(conn, g.user['id'], data)
        except Exception as problem:
            flash_problem(problem, 'Could not create the identity:')
            return render_template('identity/new.html', form=form, places=PLACES, palette=services.PALETTE), 400
        audit.log_action(conn, g.user['id'], 'identity_created', label, identity_id=identity_id)
        flash('Identity created. Add a mailbox next so it can send and read replies.', 'success')
        return redirect(url_for('views.identity_overview', identity_id=identity_id))
    return render_template('identity/new.html', form=form, places=PLACES, palette=services.PALETTE)


# ---------------------------------------------------------------------------------------------
# Identity overview and settings
# ---------------------------------------------------------------------------------------------

@main_bp.route('/identities/<identity_id>')
@auth.login_required
def identity_overview(identity_id: str):
    identity = get_owned_identity(identity_id)
    conn = db.get_db()
    state, problem = services.read_state(identity_id)
    summary = services.identity_summary(conn, identity)
    attention = services.attention_items(state) if state else None
    mailbox_row = mailbox.get_mailbox(conn, identity_id)
    active = jobs.active_jobs(conn, g.user['id'], identity_id=identity_id)
    schedules = jobs.list_schedules(conn, g.user['id'], identity_id)
    pending_suggestions = triage.pending_suggestion_count(conn, g.user['id'], identity_id)
    activity = [dict(row) for row in conn.execute(
        "SELECT a.*, i.label AS identity_label FROM audit_log a LEFT JOIN identities i ON i.id = a.identity_id "
        "WHERE a.user_id = ? AND a.identity_id = ? ORDER BY a.id DESC LIMIT 8", (g.user['id'], identity_id)).fetchall()]
    profile = (state or {}).get('profile') or {}
    regional = regions.region(profile) if profile else ''
    tip = regions.TIP if regional and not (state or {}).get('business') else ''
    return render_template(
        'identity/overview.html', page='identities', identity=identity, state=state, problem=problem,
        summary=summary, stats=summary.get('stats'), attention=attention, mailbox=mailbox_row, active_jobs=active,
        schedules=schedules, pending_suggestions=pending_suggestions, activity=activity, profile=profile,
        regional=regional, tip=tip, ai_enabled=_ai_enabled(conn), palette=services.PALETTE,
        bucket_meta=stats.BUCKET_META,
    )


@main_bp.route('/identities/<identity_id>/profile', methods=['GET', 'POST'])
@auth.login_required
def identity_profile(identity_id: str):
    identity = get_owned_identity(identity_id)
    conn = db.get_db()
    state, problem = services.read_state(identity_id)
    if request.method == 'POST':
        data = _profile_data(request.form)
        try:
            result = services.op_set_profile(identity_id, data, conn=conn)
        except Exception as exc:
            flash_problem(exc, 'The profile was not saved:')
            form = {**data, 'reply_only': data['reply_only']}
            return render_template('identity/profile.html', page='identities', identity=identity, form=form,
                                   places=PLACES, problem=problem), 400
        audit.log_action(conn, g.user['id'], 'profile_updated', 'Profile details updated', identity_id=identity_id)
        message = 'Profile saved.'
        if result.get('redrafted'):
            message += ' ' + str(len(result['redrafted'])) + ' unsent letter(s) were rewritten with the new details.'
        flash(message, 'success')
        return redirect(url_for('views.identity_profile', identity_id=identity_id))
    form = _profile_form(state)
    return render_template('identity/profile.html', page='identities', identity=identity, form=form, places=PLACES,
                           problem=problem)


@main_bp.route('/identities/<identity_id>/language', methods=['POST'])
@auth.login_required
def identity_language(identity_id: str):
    get_owned_identity(identity_id)
    conn = db.get_db()
    language = 'de' if str(request.form.get('language') or '') == 'de' else ''
    try:
        rewritten = services.op_set_language(identity_id, language)
    except Exception as problem:
        flash_problem(problem)
    else:
        audit.log_action(conn, g.user['id'], 'language_changed', language or 'english', identity_id=identity_id)
        flash('First letters will be written in German.' if language else 'First letters are written in English again.', 'success')
        if rewritten:
            flash(str(rewritten) + ' unsent letter(s) were rewritten.', 'info')
    return redirect(safe_next_url(request.form.get('next'), url_for('views.identity_overview', identity_id=identity_id)))


@main_bp.route('/identities/<identity_id>/meta', methods=['POST'])
@auth.login_required
def identity_meta(identity_id: str):
    get_owned_identity(identity_id)
    conn = db.get_db()
    try:
        services.update_identity_meta(conn, identity_id, request.form)
    except Exception as problem:
        flash_problem(problem)
    else:
        audit.log_action(conn, g.user['id'], 'identity_updated', 'Identity name/details updated', identity_id=identity_id)
        flash('Identity details saved.', 'success')
    return redirect(url_for('views.identity_overview', identity_id=identity_id))


@main_bp.route('/identities/<identity_id>/automation', methods=['POST'])
@auth.login_required
def identity_automation(identity_id: str):
    get_owned_identity(identity_id)
    conn = db.get_db()
    data = {
        'paused': truthy(request.form.get('paused')),
        'auto_send': truthy(request.form.get('auto_send')),
        'ai_mode': request.form.get('ai_mode', 'suggest'),
        'daily_send_limit': request.form.get('daily_send_limit', 20),
    }
    if data['auto_send']:
        # Sending without review is a significant choice: require an explicit acknowledgement the first time.
        identity = get_owned_identity(identity_id)
        if not identity.get('auto_send'):
            from ..security import verify_password

            password = str(request.form.get('confirm_password') or '')
            if not verify_password(g.user['password_hash'], password):
                flash('To turn on automatic sending, confirm your account password.', 'error')
                return redirect(url_for('views.identity_overview', identity_id=identity_id) + '#automation')
    try:
        services.update_identity_automation(conn, identity_id, data)
    except Exception as problem:
        flash_problem(problem)
        return redirect(url_for('views.identity_overview', identity_id=identity_id) + '#automation')
    if data['auto_send']:
        audit.log_action(conn, g.user['id'], 'auto_send_enabled',
                         'Automatic sending is ON (daily limit ' + str(data['daily_send_limit']) + ', AI mode ' + data['ai_mode'] + ')',
                         identity_id=identity_id)
    else:
        audit.log_action(conn, g.user['id'], 'automation_updated', 'Automation settings updated', identity_id=identity_id)
    flash('Automation settings saved.', 'success')
    return redirect(url_for('views.identity_overview', identity_id=identity_id) + '#automation')


@main_bp.route('/identities/<identity_id>/delete', methods=['POST'])
@auth.login_required
def identity_delete(identity_id: str):
    identity = get_owned_identity(identity_id)
    conn = db.get_db()
    from ..security import verify_password

    confirm = str(request.form.get('confirm_label') or '').strip()
    password = str(request.form.get('password') or '')
    if confirm.casefold() != identity['label'].strip().casefold():
        flash('Type the identity name exactly to confirm deletion.', 'error')
        return redirect(url_for('views.identity_overview', identity_id=identity_id) + '#danger')
    if not verify_password(g.user['password_hash'], password):
        flash('That account password is not correct.', 'error')
        return redirect(url_for('views.identity_overview', identity_id=identity_id) + '#danger')
    label = identity['label']
    services.delete_identity(conn, identity_id)
    audit.log_action(conn, g.user['id'], 'identity_deleted', label, identity_id=None)
    flash('Identity "' + label + '" and all its records were deleted.', 'success')
    return redirect(url_for('views.dashboard'))


@main_bp.route('/identities/<identity_id>/preferences', methods=['POST'])
@auth.login_required
def identity_preferences(identity_id: str):
    get_owned_identity(identity_id)
    conn = db.get_db()
    wanted = {
        'business': truthy(request.form.get('business')),
        'registered': truthy(request.form.get('registered')),
        'apps': truthy(request.form.get('avoid_apps')),
    }
    try:
        for flag, value in wanted.items():
            services.op_set_flag(identity_id, flag, value)
    except Exception as problem:
        flash_problem(problem)
    else:
        audit.log_action(conn, g.user['id'], 'preferences_updated', 'Broker preferences updated', identity_id=identity_id)
        flash('Contact preferences saved. The broker list was updated to match.', 'success')
    return redirect(url_for('views.identity_overview', identity_id=identity_id) + '#preferences')


@main_bp.route('/identities/<identity_id>/run', methods=['POST'])
@auth.login_required
def identity_run(identity_id: str):
    identity = get_owned_identity(identity_id)
    conn = db.get_db()
    kind = str(request.form.get('kind') or '').strip()
    if kind not in jobs.JOB_KINDS:
        abort(400)
    payload: dict[str, Any] = {'manual': True}
    if kind == 'routine':
        payload.update({'limit': 20, 'refresh': truthy(request.form.get('refresh')), 'read': True, 'send': True})
    if kind in ('prepare_letters', 'send_queue'):
        payload['limit'] = request.form.get('limit', 20)
    dedupe = 'manual:' + kind + ':' + identity_id
    job_id = jobs.enqueue(conn, user_id=g.user['id'], identity_id=identity_id, kind=kind, payload=payload,
                          dedupe_key=dedupe, run_after=time.time())
    if job_id is None:
        flash('That task is already queued or running for this identity.', 'info')
    else:
        audit.log_action(conn, g.user['id'], 'job_enqueued', jobs.JOB_KINDS[kind]['label'] + ' (job #' + str(job_id) + ')', identity_id=identity_id)
        flash(jobs.JOB_KINDS[kind]['label'] + ' queued. You can follow it on the Jobs page.', 'success')
    if identity.get('paused') and kind not in ('routine',):
        flash('This identity is paused; scheduled work stays off until you resume it.', 'info')
    next_url = request.form.get('next')
    if next_url:
        return redirect(safe_next_url(next_url, url_for('views.identity_overview', identity_id=identity_id)))
    return redirect(url_for('views.identity_overview', identity_id=identity_id) + '#jobs')


# ---------------------------------------------------------------------------------------------
# Mailbox settings
# ---------------------------------------------------------------------------------------------

@main_bp.route('/identities/<identity_id>/mailbox', methods=['GET', 'POST'])
@auth.login_required
def identity_mailbox(identity_id: str):
    identity = get_owned_identity(identity_id)
    conn = db.get_db()
    state, problem = services.read_state(identity_id)
    profile = (state or {}).get('profile') or {}
    if not profile:
        flash('Set up the profile before configuring a mailbox.', 'warning')
        return redirect(url_for('views.identity_profile', identity_id=identity_id))
    email = profile.get('email', '')
    row = mailbox.get_mailbox(conn, identity_id)
    if request.method == 'POST':
        action = str(request.form.get('action') or 'save')
        if action == 'delete':
            mailbox.delete_mailbox(conn, identity_id)
            engine_ctx.write_mail_json(identity_id, None)
            audit.log_action(conn, g.user['id'], 'mailbox_removed', email, identity_id=identity_id)
            flash('Mailbox settings removed.', 'success')
            return redirect(url_for('views.identity_mailbox', identity_id=identity_id))
        existing_meta = mailbox.mailbox_meta(row)
        source = {
            'email': email,
            'smtp_host': request.form.get('smtp_host', ''), 'smtp_port': request.form.get('smtp_port', ''),
            'smtp_security': request.form.get('smtp_security', ''), 'smtp_user': request.form.get('smtp_user', ''),
            'imap_host': request.form.get('imap_host', ''), 'imap_port': request.form.get('imap_port', ''),
            'imap_security': request.form.get('imap_security', ''), 'imap_user': request.form.get('imap_user', ''),
            'smtp_password': request.form.get('smtp_password', ''), 'imap_password': request.form.get('imap_password', ''),
        }
        if action == 'test':
            try:
                clean = mailbox.validate_mailbox(source, row)
                old_smtp, old_imap = mailbox.passwords(row, _box())
                smtp_pw = clean['smtp_password'] or old_smtp or ''
                imap_pw = clean['imap_password'] or old_imap or smtp_pw
                if not smtp_pw:
                    raise ValueError('Enter the mailbox app password to test the connection.')
                meta = {key: clean[key] for key in ('email', 'smtp_host', 'smtp_port', 'smtp_security', 'smtp_user',
                                                    'imap_host', 'imap_port', 'imap_security', 'imap_user')}
                result = mailbox.test_connection(meta, smtp_pw, imap_pw or smtp_pw)
            except Exception as exc:
                flash('Could not test the connection: ' + str(exc), 'error')
            else:
                for proto in ('smtp', 'imap'):
                    item = result.get(proto) or {}
                    flash(proto.upper() + ': ' + ('OK — ' if item.get('ok') else 'Failed — ') + str(item.get('message', '')), 'success' if item.get('ok') else 'error')
                audit.log_action(conn, g.user['id'], 'mailbox_tested', 'SMTP ' + ('ok' if result['smtp']['ok'] else 'failed') + ', IMAP ' + ('ok' if result['imap']['ok'] else 'failed'), identity_id=identity_id)
            return redirect(url_for('views.identity_mailbox', identity_id=identity_id))
        try:
            saved = mailbox.save_mailbox(conn, _box(), identity_id, email, source)
            engine_ctx.write_mail_json(identity_id, mailbox.mailbox_meta(saved))
        except Exception as exc:
            flash('The mailbox was not saved: ' + str(exc), 'error')
            return redirect(url_for('views.identity_mailbox', identity_id=identity_id))
        audit.log_action(conn, g.user['id'], 'mailbox_saved', 'SMTP ' + saved['smtp_host'] + ', IMAP ' + saved['imap_host'], identity_id=identity_id)
        flash('Mailbox saved. Use "Test connection" to check the sign-in.', 'success')
        return redirect(url_for('views.identity_mailbox', identity_id=identity_id))
    if row:
        meta = mailbox.mailbox_meta(row)
        form = {**meta, 'smtp_port': meta['smtp_port'], 'imap_port': meta['imap_port']}
    else:
        defaults = mailbox.provider_defaults(email)
        form = {'email': email, **defaults, 'smtp_user': email, 'imap_user': email}
    form['email'] = email
    return render_template('identity/mailbox.html', page='identities', identity=identity, form=form, saved=bool(row),
                           problem=problem, security_choices=mailbox.SECURITY_CHOICES, mailbox=row)


# ---------------------------------------------------------------------------------------------
# Brokers
# ---------------------------------------------------------------------------------------------

@main_bp.route('/identities/<identity_id>/brokers', methods=['GET', 'POST'])
@auth.login_required
def identity_brokers(identity_id: str):
    identity = get_owned_identity(identity_id)
    conn = db.get_db()
    if request.method == 'POST':
        action = str(request.form.get('action') or '')
        back = safe_next_url(request.form.get('next'), url_for('views.identity_brokers', identity_id=identity_id))
        if action not in ('add', 'skip', 'fix', 'prepare'):
            abort(400)
        try:
            if action == 'add':
                key = services.op_add_broker(identity_id, request.form.get('name', ''), request.form.get('email', ''), request.form.get('website', ''))
                fresh_state, _ = services.read_state(identity_id)
                name = ((fresh_state or {}).get('brokers') or {}).get(key, {}).get('name') or key
                audit.log_action(conn, g.user['id'], 'broker_added', name, identity_id=identity_id)
                flash('Added "' + name + '" as a broker of your own.', 'success')
            elif action == 'skip':
                result = services.op_skip(identity_id, request.form.get('match', ''), truthy(request.form.get('undo')))
                changed = result.get('brokers') or []
                audit.log_action(conn, g.user['id'], 'broker_skipped' if not truthy(request.form.get('undo')) else 'broker_unskipped',
                                 ', '.join(changed)[:400], identity_id=identity_id)
                if not changed:
                    flash('No broker matched that name.', 'warning')
                else:
                    flash(('Skipped: ' if not truthy(request.form.get('undo')) else 'Restored: ') + ', '.join(changed) + '.', 'success')
            elif action == 'fix':
                email = str(request.form.get('email') or '').strip() or None
                page = str(request.form.get('page') or '').strip() or None
                result = services.op_fix(identity_id, request.form.get('match', ''), email, page, truthy(request.form.get('undo')))
                audit.log_action(conn, g.user['id'], 'broker_fixed', str(request.form.get('match', ''))[:120] + (' -> ' + (email or page or '')), identity_id=identity_id)
                flash('Broker contact details updated.' if not truthy(request.form.get('undo')) else 'Correction removed.', 'success')
            elif action == 'prepare':
                key = str(request.form.get('key') or '')
                form_mode = truthy(request.form.get('form'))
                result = services.op_prepare_for_broker(identity_id, key, form=form_mode)
                if result.get('written'):
                    audit.log_action(conn, g.user['id'], 'sheet_written', key, identity_id=identity_id)
                    if form_mode:
                        flash('Form sheet written. It is on the Forms page.', 'success')
                        return redirect(url_for('views.identity_forms', identity_id=identity_id))
                    flash('Letter written. Review it on the Send page.', 'success')
                    return redirect(url_for('views.identity_send', identity_id=identity_id))
                flash(result.get('reason') or 'Nothing was written for that broker.', 'warning')
            else:
                abort(400)
        except Exception as exc:
            flash_problem(exc)
        return redirect(back)
    state, problem = services.read_state(identity_id)
    if state is None:
        return render_template('identity/brokers.html', page='identities', identity=identity, problem=problem,
                               rows=None, filters={}, kinds_map=engine_kinds.TYPES, optouts=engine_kinds.OPTOUTS,
                               kinds_list=list(engine_kinds.TYPES.items()))
    filters = {
        'q': request.args.get('q', '')[:120], 'kind': request.args.get('kind', ''), 'way': request.args.get('way', ''),
        'status': request.args.get('status', ''), 'registered': truthy(request.args.get('registered')),
        'page': request.args.get('page', 1),
    }
    try:
        rows = services.broker_rows(state, q=filters['q'], kind=filters['kind'], way=filters['way'],
                                    registered=filters['registered'], status=filters['status'], page=filters['page'])
    except Exception as exc:
        flash_problem(exc)
        rows = services.broker_rows(state)
    profile = state.get('profile') or {}
    return render_template(
        'identity/brokers.html', page='identities', identity=identity, problem=problem, rows=rows, filters=filters,
        kinds_map=engine_kinds.TYPES, optouts=engine_kinds.OPTOUTS, kinds_list=list(engine_kinds.TYPES.items()),
        registered_mode=bool(state.get('registered')), business_on=bool(state.get('business')),
        apps_avoided=roster.apps_avoided(state), profile=profile,
    )


# ---------------------------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------------------------

@main_bp.route('/identities/<identity_id>/requests')
@auth.login_required
def identity_requests(identity_id: str):
    identity = get_owned_identity(identity_id)
    state, problem = services.read_state(identity_id)
    filters = {
        'q': request.args.get('q', '')[:120], 'bucket': request.args.get('bucket', ''),
        'sort': request.args.get('sort', 'recent'), 'page': request.args.get('page', 1),
    }
    rows = services.request_rows(state, **filters) if state else None
    return render_template('identity/requests.html', page='identities', identity=identity, state=state, problem=problem,
                           rows=rows, filters=filters, bucket_meta=stats.BUCKET_META)


@main_bp.route('/identities/<identity_id>/requests/<ref>')
@auth.login_required
def request_detail(identity_id: str, ref: str):
    identity = get_owned_identity(identity_id)
    ref = str(ref or '').lower()
    if not engine_ctx.valid_ref(ref):
        abort(404)
    conn = db.get_db()
    state, problem = services.read_state(identity_id)
    if state is None:
        return render_template('identity/request_detail.html', page='identities', identity=identity, state=None,
                               problem=problem, request=None, detail=None, suggestions=[], results=[], region_note='')
    detail = services.request_detail(state, ref)
    if detail is None:
        abort(404)
    suggestions = triage.list_suggestions(conn, g.user['id'], identity_id=identity_id, ref=ref, limit=20)
    results = [dict(row) for row in conn.execute(
        'SELECT * FROM reply_results WHERE identity_id = ? AND ref = ? ORDER BY id DESC LIMIT 10', (identity_id, ref)).fetchall()]
    for row in results:
        import json

        try:
            row['answer'] = json.loads(row['answer']) if row.get('answer') else None
        except ValueError:
            row['answer'] = None
    region_note = ''
    profile = state.get('profile') or {}
    if regions.region(profile) and not state.get('business'):
        region_note = regions.TIP
    return render_template('identity/request_detail.html', page='identities', identity=identity, state=state,
                           problem=problem, request=state['requests'].get(ref), detail=detail, suggestions=suggestions,
                           results=results, region_note=region_note)


@main_bp.route('/identities/<identity_id>/requests/<ref>/mark-sent', methods=['POST'])
@auth.login_required
def request_mark_sent(identity_id: str, ref: str):
    get_owned_identity(identity_id)
    ref = str(ref or '').lower()
    if not engine_ctx.valid_ref(ref):
        abort(404)
    conn = db.get_db()
    label = str(request.form.get('label') or '').strip()[:60]
    token = services._mail_token(ref, label)
    try:
        done = services.op_mark_sent(identity_id, [token])
    except Exception as exc:
        flash_problem(exc)
    else:
        audit.log_action(conn, g.user['id'], 'marked_sent', ', '.join(done)[:200], identity_id=identity_id)
        flash('Marked as sent: ' + (', '.join(done) or ref) + '.', 'success')
    return redirect(url_for('views.request_detail', identity_id=identity_id, ref=ref))


@main_bp.route('/identities/<identity_id>/requests/<ref>/their-ref', methods=['POST'])
@auth.login_required
def request_their_ref(identity_id: str, ref: str):
    get_owned_identity(identity_id)
    conn = db.get_db()
    try:
        result = services.op_set_their_ref(identity_id, ref, request.form.get('number', ''))
    except Exception as exc:
        flash_problem(exc)
    else:
        audit.log_action(conn, g.user['id'], 'their_ref_set', result['ref'] + ' -> ' + result['their_ref'], identity_id=identity_id)
        flash('Saved the broker\'s reference "' + result['their_ref'] + '".', 'success')
    return redirect(url_for('views.request_detail', identity_id=identity_id, ref=ref.lower()))


@main_bp.route('/identities/<identity_id>/requests/<ref>/set-aside', methods=['POST'])
@auth.login_required
def request_set_aside(identity_id: str, ref: str):
    get_owned_identity(identity_id)
    conn = db.get_db()
    label = str(request.form.get('label') or '').strip().lower()[:60]
    result_skipped_request = False
    try:
        result = services.op_set_aside(identity_id, ref, label)
    except Exception as exc:
        flash_problem(exc)
    else:
        result_skipped_request = bool(result.get('brokers') and not result.get('set_aside'))
        audit.log_action(conn, g.user['id'], 'request_set_aside', ref + (':' + label if label else ''), identity_id=identity_id)
        if result.get('set_aside'):
            flash('Set aside, not sent: ' + ', '.join(result['set_aside'])[:200] + '.', 'success')
        elif result.get('brokers'):
            flash('Skipped: ' + ', '.join(result['brokers'])[:200] + '.', 'success')
        else:
            flash('Nothing was waiting to go for that request.', 'info')
    if result_skipped_request:
        return redirect(url_for('views.identity_requests', identity_id=identity_id))
    return redirect(url_for('views.request_detail', identity_id=identity_id, ref=str(ref).lower()))


@main_bp.route('/identities/<identity_id>/requests/<ref>/reply', methods=['POST'])
@auth.login_required
def request_reply(identity_id: str, ref: str):
    identity = get_owned_identity(identity_id)
    ref = str(ref or '').lower()
    if not engine_ctx.valid_ref(ref):
        abort(404)
    conn = db.get_db()
    text = str(request.form.get('text') or '')
    sender = str(request.form.get('sender') or '').strip()
    if not text.strip():
        flash('Paste the reply text from the broker first.', 'error')
        return redirect(url_for('views.request_detail', identity_id=identity_id, ref=ref.lower()))
    try:
        outcome = triage.analyze_pasted(conn, _box(), identity, ref.lower(), text[:200000], sender)
    except Exception as exc:
        flash_problem(exc, 'The reply could not be read:')
        return redirect(url_for('views.request_detail', identity_id=identity_id, ref=ref.lower()))
    audit.log_action(conn, g.user['id'], 'reply_read', str(outcome['result'].get('kind', '')), identity_id=identity_id)
    flash('Reply read as "' + str(outcome['result'].get('kind', '')).replace('_', ' ') + '": ' + str(outcome['result'].get('meaning', ''))[:500], 'success')
    ai_info = outcome.get('ai') or {}
    for note in (ai_info.get('notes') or [])[:4]:
        flash(note, 'info')
    for item in (ai_info.get('classifications') or [])[:3]:
        flash('AI suggestion: ' + item['kind'].replace('_', ' ') + ' (' + str(int(round(item['confidence'] * 100))) + '% confidence) — review it below.', 'info')
    return redirect(url_for('views.request_detail', identity_id=identity_id, ref=ref.lower()) + '#replies')


def _form_action(identity_id: str, conn, ref: str, action: str, url: str = '') -> str:
    """Shared handler for form actions. Returns a message to flash."""
    ref = str(ref or '').strip().lower()
    if not engine_ctx.valid_ref(ref):
        raise services.ServiceError('That is not a valid request reference.')
    if action == 'noid':
        result = services.op_form_demands_id(identity_id, ref)
        message = str(result.get('meaning') or 'Recorded: their form demands ID, so the request continues by email.')
    elif action in ('broken', 'details', 'retry'):
        result = services.op_form_problem(identity_id, ref, action)
        message = str(result.get('meaning') or 'Form problem recorded.')
    elif action == 'submitted':
        done = services.op_mark_sent(identity_id, [ref])
        message = 'Marked as submitted: ' + ', '.join(done) + '.'
    elif action == 'check':
        result = services.op_check_form(identity_id, ref, url)
        message = 'Form check: ' + str(result.get('meaning') or 'completed.')
    else:
        raise services.ServiceError('Unknown form action.')
    audit.log_action(conn, g.user['id'], 'form_' + action, ref, identity_id=identity_id)
    return message


@main_bp.route('/identities/<identity_id>/requests/<ref>/form', methods=['POST'])
@auth.login_required
def request_form_action(identity_id: str, ref: str):
    get_owned_identity(identity_id)
    conn = db.get_db()
    action = str(request.form.get('action') or '')
    try:
        message = _form_action(identity_id, conn, ref, action, str(request.form.get('url') or '').strip())
        flash(message[:600], 'success')
    except Exception as exc:
        flash_problem(exc)
    return redirect(url_for('views.request_detail', identity_id=identity_id, ref=str(ref).lower()) + '#form')


# ---------------------------------------------------------------------------------------------
# Send queue
# ---------------------------------------------------------------------------------------------

@main_bp.route('/identities/<identity_id>/send', methods=['GET', 'POST'])
@auth.login_required
def identity_send(identity_id: str):
    identity = get_owned_identity(identity_id)
    conn = db.get_db()
    if request.method == 'POST':
        action = str(request.form.get('action') or 'send')
        try:
            if action == 'send':
                limit = services._clean_limit(request.form.get('limit'), 20)
                accept = truthy(request.form.get('accept_warning'))
                outcome = services.op_send(identity_id, conn, _box(), limit=limit, accept_warning=accept)
                services.record_sent_audit(conn, identity_id, outcome['sent'], outcome['bounced'])
                audit.log_action(conn, g.user['id'], 'queue_sent',
                                 'sent ' + str(len(outcome['sent'])) + ', bounced ' + str(len(outcome['bounced'])) +
                                 ', refused ' + str(len(outcome['refused'])), identity_id=identity_id)
                if outcome['sent']:
                    flash('Sent ' + str(len(outcome['sent'])) + ' email(s): ' + ', '.join(outcome['sent'])[:300] + '.', 'success')
                if outcome['bounced']:
                    flash('Bounced: ' + '; '.join(outcome['bounced'])[:300] + '. Those brokers were updated.', 'warning')
                if outcome['refused']:
                    flash('Your mail server refused: ' + '; '.join(outcome['refused'])[:300] + '. They stay queued.', 'error')
                if outcome.get('note') and not outcome['sent']:
                    flash(outcome['note'][:400], 'info' if not outcome.get('held_new') else 'warning')
                if outcome.get('held_new') and accept:
                    flash('The first-use warning was checked but more letters were held. Review them again.', 'warning')
            elif action == 'mark_sent':
                label = str(request.form.get('label') or '').strip()[:60]
                ref = str(request.form.get('ref') or '').strip().lower()
                token = services._mail_token(ref, label)
                done = services.op_mark_sent(identity_id, [token])
                audit.log_action(conn, g.user['id'], 'marked_sent', ', '.join(done)[:200], identity_id=identity_id)
                flash('Marked as sent: ' + ', '.join(done) + '.', 'success')
            elif action == 'set_aside':
                label = str(request.form.get('label') or '').strip().lower()[:60]
                ref = str(request.form.get('ref') or '').strip().lower()
                result = services.op_set_aside(identity_id, ref, label)
                audit.log_action(conn, g.user['id'], 'mail_set_aside', ref + (':' + label if label else ''), identity_id=identity_id)
                if result.get('set_aside'):
                    flash('Set aside, not sent: ' + ', '.join(result['set_aside'])[:200] + '.', 'success')
                elif result.get('brokers'):
                    flash('Skipped, not sent: ' + ', '.join(result['brokers'])[:200] + '. No letter will go to them.', 'success')
                else:
                    flash('Nothing was waiting to go for that email.', 'info')
            elif action == 'draft':
                ref = str(request.form.get('ref') or '').strip().lower()
                label = str(request.form.get('label') or '').strip()
                made = triage.generate_draft(conn, _box(), identity, ref, label, instruction=str(request.form.get('instruction') or ''))
                if made.get('suggestion_id'):
                    flash('AI draft is ready for review.', 'success')
                    return redirect(url_for('automation.suggestion_detail', suggestion_id=made['suggestion_id']))
                flash('AI draft is ready.', 'success')
            else:
                abort(400)
        except Exception as exc:
            flash_problem(exc)
        return redirect(url_for('views.identity_send', identity_id=identity_id))
    state, problem = services.read_state(identity_id)
    queued = services.queued_items(state) if state else []
    needs_warning = bool(state and tracker.needs_letters_warning(state))
    daily_limit = int(identity.get('daily_send_limit') or 20)
    sent_today = services.sent_today(conn, identity_id)
    pending = [item for item in triage.list_suggestions(conn, g.user['id'], identity_id=identity_id, status='pending', limit=10)
               if item.get('draft_body') or item.get('label') == 'request']
    return render_template(
        'identity/send.html', page='identities', identity=identity, state=state, problem=problem, queued=queued,
        needs_warning=needs_warning, warning=tracker.LETTERS_WARNING, daily_limit=daily_limit, sent_today=sent_today,
        remaining=max(0, daily_limit - sent_today), mailbox=mailbox.get_mailbox(conn, identity_id),
        pending_drafts=pending, has_profile=bool(state and state.get('profile')),
        ai_enabled=_ai_enabled(conn) and identity.get('ai_mode') != 'off',
    )


# ---------------------------------------------------------------------------------------------
# Forms
# ---------------------------------------------------------------------------------------------

@main_bp.route('/identities/<identity_id>/forms', methods=['GET', 'POST'])
@auth.login_required
def identity_forms(identity_id: str):
    identity = get_owned_identity(identity_id)
    conn = db.get_db()
    if request.method == 'POST':
        action = str(request.form.get('action') or '')
        ref = str(request.form.get('ref') or '')
        try:
            message = _form_action(identity_id, conn, ref, action, str(request.form.get('url') or '').strip())
            flash(message[:600], 'success')
        except Exception as exc:
            flash_problem(exc)
        return redirect(url_for('views.identity_forms', identity_id=identity_id))
    state, problem = services.read_state(identity_id)
    forms = services.waiting_forms(state) if state else []
    return render_template('identity/forms.html', page='identities', identity=identity, state=state, problem=problem,
                           forms=forms)


# ---------------------------------------------------------------------------------------------
# Replies
# ---------------------------------------------------------------------------------------------

@main_bp.route('/identities/<identity_id>/replies', methods=['GET', 'POST'])
@auth.login_required
def identity_replies(identity_id: str):
    identity = get_owned_identity(identity_id)
    conn = db.get_db()
    if request.method == 'POST':
        action = str(request.form.get('action') or 'paste')
        if action == 'paste':
            ref = str(request.form.get('ref') or '').strip().lower() or None
            text = str(request.form.get('text') or '')
            sender = str(request.form.get('sender') or '').strip()
            if not text.strip():
                flash('Paste the reply text from the broker first.', 'error')
                return redirect(url_for('views.identity_replies', identity_id=identity_id))
            try:
                outcome = triage.analyze_pasted(conn, _box(), identity, ref, text[:200000], sender)
            except Exception as exc:
                flash_problem(exc, 'The reply could not be read:')
                return redirect(url_for('views.identity_replies', identity_id=identity_id))
            result = outcome['result']
            audit.log_action(conn, g.user['id'], 'reply_read', str(result.get('kind', '')), identity_id=identity_id)
            flash('Reply read as "' + str(result.get('kind', '')).replace('_', ' ') + '": ' + str(result.get('meaning', ''))[:500], 'success')
            ai_info = outcome.get('ai') or {}
            for note in (ai_info.get('notes') or [])[:4]:
                flash(note, 'info')
            if result.get('ref') and engine_ctx.valid_ref(result.get('ref')):
                return redirect(url_for('views.request_detail', identity_id=identity_id, ref=result['ref']) + '#replies')
            return redirect(url_for('views.identity_replies', identity_id=identity_id))
        if action == 'sync':
            if not mailbox.get_mailbox(conn, identity_id):
                flash('Add a mailbox for this identity first.', 'warning')
                return redirect(url_for('views.identity_replies', identity_id=identity_id))
            job_id = jobs.enqueue(conn, user_id=g.user['id'], identity_id=identity_id, kind='sync_inbox',
                                  payload={'manual': True}, dedupe_key='manual:sync_inbox:' + identity_id)
            if job_id is None:
                flash('A mailbox check is already queued or running for this identity.', 'info')
            else:
                audit.log_action(conn, g.user['id'], 'job_enqueued', 'Read mailbox (job #' + str(job_id) + ')', identity_id=identity_id)
                flash('Mailbox check queued. Results appear here when it finishes.', 'success')
            return redirect(url_for('views.identity_replies', identity_id=identity_id))
        if action == 'teach':
            kind = str(request.form.get('kind') or '').strip().lower()
            phrase = str(request.form.get('phrase') or '').strip()
            ref = str(request.form.get('ref') or '').strip().lower()
            text = str(request.form.get('text') or '')
            try:
                if ref and text.strip():
                    if not engine_ctx.valid_ref(ref):
                        raise services.ServiceError('That reference looks wrong.')
                    result = services.op_teach_and_reread(identity_id, ref, text[:200000], kind, phrase)
                    audit.log_action(conn, g.user['id'], 'rule_taught', kind + ': ' + phrase[:120], identity_id=identity_id)
                    flash('Rule taught and the reply re-read as "' + str(result.get('kind', '')).replace('_', ' ') + '".', 'success')
                else:
                    result = services.op_teach(identity_id, kind, phrase)
                    audit.log_action(conn, g.user['id'], 'rule_taught', kind + ': ' + phrase[:120], identity_id=identity_id)
                    flash(str(result.get('message') or 'Rule taught.')[:300], 'success')
            except Exception as exc:
                flash_problem(exc)
            return redirect(url_for('views.identity_replies', identity_id=identity_id))
        abort(400)
    state, problem = services.read_state(identity_id)
    results = services.recent_reply_results(conn, identity_id, 40)
    suggestions = triage.list_suggestions(conn, g.user['id'], identity_id=identity_id, limit=40)
    active = [job for job in jobs.active_jobs(conn, g.user['id']) if job.get('identity_id') == identity_id and job['kind'] == 'sync_inbox']
    learned = list((state or {}).get('learned') or [])
    return render_template(
        'identity/replies.html', page='identities', identity=identity, state=state, problem=problem, results=results,
        suggestions=suggestions, sync_jobs=active, learned=learned, mailbox=mailbox.get_mailbox(conn, identity_id),
        teach_kinds=[k for k in ('done', 'no_record', 'suppressed', 'received', 'wants_id', 'wants_details', 'use_form', 'click_link', 'refused', 'moved', 'bounced')],
        has_profile=bool(state and state.get('profile')),
    )
