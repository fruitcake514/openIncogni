"""Schedules, jobs and AI suggestion review pages."""

from __future__ import annotations

import math
import time
from typing import Any

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for

from .. import audit, auth, db, jobs, services, triage
from ..security import safe_next_url
from .common import flash_problem, get_owned_identity, truthy

automation_bp = Blueprint('automation', __name__)


def _box():
    return current_app.extensions['openincogni']['secret_box']


# ---------------------------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------------------------

def _options_from_form(kind: str, form) -> dict[str, Any]:
    allowed = jobs.JOB_KINDS.get(kind, {}).get('options', ())
    options: dict[str, Any] = {}
    if 'limit' in allowed and form.get('limit') not in (None, ''):
        options['limit'] = form.get('limit')
    if 'form_limit' in allowed and form.get('form_limit') not in (None, ''):
        options['form_limit'] = form.get('form_limit')
    if 'match' in allowed and str(form.get('match') or '').strip():
        options['match'] = str(form.get('match')).strip()[:120]
    if 'kind' in allowed and str(form.get('kind_filter') or '').strip():
        options['kind'] = str(form.get('kind_filter')).strip()
    if 'everything' in allowed:
        options['everything'] = truthy(form.get('everything'))
    if 'registered' in allowed:
        options['registered'] = truthy(form.get('registered'))
    if 'refresh' in allowed:
        options['refresh'] = truthy(form.get('refresh'))
    if 'read' in allowed:
        options['read'] = truthy(form.get('read'))
    if 'send' in allowed:
        options['send'] = truthy(form.get('send'))
    return options


def _schedule_data(form, kind: str, *, updating: bool = False) -> dict[str, Any]:
    preset = str(form.get('cron_preset') or '').strip()
    custom = str(form.get('cron_custom') or '').strip()
    cron_expr = custom if (not preset or preset == 'custom') else preset
    data: dict[str, Any] = {
        'kind': kind,
        'name': str(form.get('name') or '').strip(),
        'cron': cron_expr,
        'timezone': str(form.get('timezone') or g.user.get('timezone') or 'UTC').strip(),
        'max_attempts': form.get('max_attempts', 3),
        'retry_backoff_seconds': form.get('retry_backoff_seconds', 300),
        'options': _options_from_form(kind, form),
    }
    if not updating:
        data['enabled'] = truthy(form.get('enabled', 'on'))
    return data


@automation_bp.route('/schedules', methods=['GET', 'POST'])
@auth.login_required
def schedules():
    conn = db.get_db()
    if request.method == 'POST':
        identity_id = str(request.form.get('identity_id') or '')
        identity = get_owned_identity(identity_id)
        kind = str(request.form.get('kind') or 'routine').strip()
        if kind not in jobs.JOB_KINDS:
            flash('The schedule was not created: choose a valid task for the schedule.', 'error')
            return redirect(url_for('automation.schedules', identity=identity_id))
        try:
            data = _schedule_data(request.form, kind)
            schedule_id = jobs.create_schedule(conn, g.user['id'], identity_id, data)
        except Exception as exc:
            flash_problem(exc, 'The schedule was not created:')
            return redirect(url_for('automation.schedules', identity=identity_id))
        audit.log_action(conn, g.user['id'], 'schedule_created', jobs.JOB_KINDS[kind]['label'] + ' — ' + data['cron'],
                         identity_id=identity_id)
        flash('Schedule created: ' + jobs.JOB_KINDS[kind]['label'] + ' (' + data['cron'] + ').', 'success')
        return redirect(url_for('automation.schedules', identity=identity_id))
    chosen_identity = str(request.args.get('identity') or '')
    if chosen_identity and not services.get_identity(conn, chosen_identity, g.user['id']):
        abort(404)
    all_schedules = jobs.list_schedules(conn, g.user['id'], chosen_identity or None)
    identities = services.list_identities(conn, g.user['id'])
    return render_template('schedules.html', page='schedules', schedules=all_schedules, identities=identities,
                           chosen_identity=chosen_identity)


@automation_bp.route('/schedules/<int:schedule_id>/update', methods=['POST'])
@auth.login_required
def schedule_update(schedule_id: int):
    conn = db.get_db()
    existing = jobs.get_schedule(conn, schedule_id, g.user['id'])
    if not existing:
        abort(404)
    get_owned_identity(existing['identity_id'])
    try:
        data = _schedule_data(request.form, existing['kind'], updating=True)
        jobs.update_schedule(conn, g.user['id'], schedule_id, data)
    except Exception as exc:
        flash_problem(exc, 'The schedule was not saved:')
        return redirect(url_for('automation.schedules', identity=existing['identity_id']))
    audit.log_action(conn, g.user['id'], 'schedule_updated', existing['name'] + ' — ' + data['cron'],
                     identity_id=existing['identity_id'])
    flash('Schedule "' + (data.get('name') or existing['name']) + '" saved.', 'success')
    return redirect(url_for('automation.schedules', identity=existing['identity_id']) + '#schedule-' + str(schedule_id))


@automation_bp.route('/schedules/<int:schedule_id>/toggle', methods=['POST'])
@auth.login_required
def schedule_toggle(schedule_id: int):
    conn = db.get_db()
    existing = jobs.get_schedule(conn, schedule_id, g.user['id'])
    if not existing:
        abort(404)
    enabled = not bool(existing['enabled'])
    try:
        jobs.update_schedule(conn, g.user['id'], schedule_id, {'enabled': enabled})
    except Exception as exc:
        flash_problem(exc)
    else:
        audit.log_action(conn, g.user['id'], 'schedule_toggled', existing['name'] + (' on' if enabled else ' off'),
                         identity_id=existing['identity_id'])
        flash('Schedule "' + existing['name'] + '" is now ' + ('enabled' if enabled else 'paused') + '.', 'success')
    return redirect(url_for('automation.schedules', identity=existing['identity_id']) + '#schedule-' + str(schedule_id))


@automation_bp.route('/schedules/<int:schedule_id>/run', methods=['POST'])
@auth.login_required
def schedule_run(schedule_id: int):
    conn = db.get_db()
    existing = jobs.get_schedule(conn, schedule_id, g.user['id'])
    if not existing:
        abort(404)
    get_owned_identity(existing['identity_id'])
    try:
        job_id = jobs.run_schedule_now(conn, g.user['id'], schedule_id)
    except Exception as exc:
        flash_problem(exc)
    else:
        if job_id is None:
            flash('That schedule already has a run queued or running.', 'info')
        else:
            audit.log_action(conn, g.user['id'], 'job_enqueued', existing['name'] + ' (job #' + str(job_id) + ')',
                             identity_id=existing['identity_id'])
            flash('Ran "' + existing['name'] + '" now: job #' + str(job_id) + ' queued.', 'success')
    return redirect(url_for('automation.schedules', identity=existing['identity_id']) + '#schedule-' + str(schedule_id))


@automation_bp.route('/schedules/<int:schedule_id>/delete', methods=['POST'])
@auth.login_required
def schedule_delete(schedule_id: int):
    conn = db.get_db()
    existing = jobs.get_schedule(conn, schedule_id, g.user['id'])
    if not existing:
        abort(404)
    jobs.delete_schedule(conn, g.user['id'], schedule_id)
    audit.log_action(conn, g.user['id'], 'schedule_deleted', existing['name'], identity_id=existing['identity_id'])
    flash('Schedule "' + existing['name'] + '" deleted.', 'success')
    return redirect(url_for('automation.schedules', identity=existing['identity_id']))


# ---------------------------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------------------------

@automation_bp.route('/jobs')
@auth.login_required
def job_list():
    conn = db.get_db()
    chosen_identity = str(request.args.get('identity') or '')
    if chosen_identity and not services.get_identity(conn, chosen_identity, g.user['id']):
        abort(404)
    status = str(request.args.get('status') or '')
    kind = str(request.args.get('kind') or '')
    try:
        page = max(1, int(request.args.get('page') or 1))
    except (TypeError, ValueError):
        page = 1
    size = 25
    items, total = jobs.list_jobs(conn, g.user['id'], identity_id=chosen_identity or None, status=status, kind=kind,
                                  limit=size, offset=(page - 1) * size)
    pages = max(1, math.ceil(total / size)) if total else 1
    if page > pages:
        page = pages
        items, total = jobs.list_jobs(conn, g.user['id'], identity_id=chosen_identity or None, status=status, kind=kind,
                                      limit=size, offset=(page - 1) * size)
    identities = services.list_identities(conn, g.user['id'])
    return render_template('jobs.html', page='jobs', jobs=items, total=total, pages=pages, current_page=page,
                           identities=identities, filters={'identity': chosen_identity, 'status': status, 'kind': kind},
                           status_labels=jobs.STATUS_LABELS)


@automation_bp.route('/jobs/<int:job_id>/<action>', methods=['POST'])
@auth.login_required
def job_action(job_id: int, action: str):
    conn = db.get_db()
    job = jobs.get_job(conn, job_id, g.user['id'])
    if not job:
        abort(404)
    back = safe_next_url(request.form.get('next'), url_for('automation.job_list'))
    if action == 'cancel':
        ok = jobs.cancel_job(conn, g.user['id'], job_id)
        flash('Job #' + str(job_id) + ' cancelled.' if ok else 'That job is already running or finished and cannot be cancelled.', 'success' if ok else 'warning')
        if ok:
            audit.log_action(conn, g.user['id'], 'job_cancelled', 'Job #' + str(job_id), identity_id=job.get('identity_id'))
    elif action in ('retry', 'run'):
        ok = jobs.retry_job(conn, g.user['id'], job_id) if action == 'retry' else jobs.run_job_now(conn, g.user['id'], job_id)
        flash(('Job #' + str(job_id) + ' queued again.') if ok else 'That job cannot be retried from its current state.', 'success' if ok else 'warning')
        if ok:
            audit.log_action(conn, g.user['id'], 'job_requeued', 'Job #' + str(job_id), identity_id=job.get('identity_id'))
    else:
        abort(404)
    return redirect(back)


# ---------------------------------------------------------------------------------------------
# AI suggestions
# ---------------------------------------------------------------------------------------------

@automation_bp.route('/suggestions')
@auth.login_required
def suggestion_list():
    conn = db.get_db()
    chosen_identity = str(request.args.get('identity') or '')
    if chosen_identity and not services.get_identity(conn, chosen_identity, g.user['id']):
        abort(404)
    status = str(request.args.get('status') or '')
    items = triage.list_suggestions(conn, g.user['id'], identity_id=chosen_identity or None, status=status, limit=100)
    identities = services.list_identities(conn, g.user['id'])
    return render_template('suggestions.html', page='suggestions', suggestions=items, identities=identities,
                           filters={'identity': chosen_identity, 'status': status})


@automation_bp.route('/suggestions/<int:suggestion_id>')
@auth.login_required
def suggestion_detail(suggestion_id: int):
    conn = db.get_db()
    suggestion = triage.get_suggestion(conn, suggestion_id, g.user['id'])
    if not suggestion:
        abort(404)
    identity = get_owned_identity(suggestion['identity_id'])
    state, _ = services.read_state(identity['id'])
    detail = services.request_detail(state, suggestion['ref']) if state else None
    from .. import ai

    cfg = ai.load_settings(conn, g.user['id'], _box())
    ai_available = not ai.config_problem(cfg)
    return render_template('suggestion_detail.html', page='suggestions', suggestion=suggestion, identity=identity,
                           detail=detail, ai_available=ai_available)


@automation_bp.route('/suggestions/<int:suggestion_id>/apply', methods=['POST'])
@auth.login_required
def suggestion_apply(suggestion_id: int):
    conn = db.get_db()
    suggestion = triage.get_suggestion(conn, suggestion_id, g.user['id'])
    if not suggestion:
        abort(404)
    identity = get_owned_identity(suggestion['identity_id'])
    try:
        outcome = triage.apply_suggestion(conn, _box(), identity, suggestion_id, auto_send=False)
    except Exception as exc:
        flash_problem(exc, 'The suggestion was not applied:')
        return redirect(url_for('automation.suggestion_detail', suggestion_id=suggestion_id))
    audit.log_action(conn, g.user['id'], 'ai_suggestion_applied', suggestion.get('kind', ''), identity_id=identity['id'])
    flash('AI suggestion applied' + (' (draft updated in the send queue).' if outcome.get('draft') else '.') + ' Review the queued email before sending.', 'success')
    for note in outcome.get('notes') or []:
        flash(note, 'info')
    if suggestion.get('ref') and services.get_identity(conn, identity['id'], g.user['id']):
        return redirect(url_for('views.request_detail', identity_id=identity['id'], ref=suggestion['ref']) + '#replies')
    return redirect(url_for('automation.suggestion_detail', suggestion_id=suggestion_id))


@automation_bp.route('/suggestions/<int:suggestion_id>/dismiss', methods=['POST'])
@auth.login_required
def suggestion_dismiss(suggestion_id: int):
    conn = db.get_db()
    suggestion = triage.get_suggestion(conn, suggestion_id, g.user['id'])
    if not suggestion:
        abort(404)
    dismissed = triage.dismiss_suggestion(conn, g.user['id'], suggestion_id)
    flash('Suggestion dismissed.' if dismissed else 'That suggestion was already handled.', 'success' if dismissed else 'info')
    if dismissed:
        audit.log_action(conn, g.user['id'], 'ai_suggestion_dismissed', suggestion.get('kind', ''), identity_id=suggestion['identity_id'])
    return redirect(safe_next_url(request.form.get('next'), url_for('automation.suggestion_list')))
