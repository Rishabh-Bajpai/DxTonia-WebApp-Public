from flask import Blueprint, g, render_template, request, redirect, url_for, flash, current_app, Response, send_file, session, jsonify
from collections import deque
import io
import math
import os
import json
import re
import secrets
import time
from datetime import datetime
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit
from redis.exceptions import RedisError
from rq.command import send_stop_job_command
from rq.exceptions import InvalidJobOperation
from rq.job import Job
from rq.exceptions import NoSuchJobError
from app import monitoring
from app.extensions import db
from app.services.auth_service import AuthService
from app.services.project_service import ProjectService
from app.queue import create_redis_connection
from app.services.video_service import VideoService
from app.services.visualization_service import VisualizationService
from app.services.workflow_service import WORKFLOW_STEP_KEYS, classify_workflow_error, get_default_workflow_step
from scripts.backup_data import list_backups, run_backup
from scripts.backup_schedule import build_schedule_summary, get_schedule_log_path
from scripts.restore_data import run_restore

bp = Blueprint('main', __name__)


def _get_csrf_token():
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return token


def _get_script_nonce():
    nonce = getattr(g, '_script_nonce', None)
    if not nonce:
        nonce = secrets.token_urlsafe(24)
        g._script_nonce = nonce
    return nonce


def _is_safe_redirect_target(target):
    if not target or not isinstance(target, str):
        return False
    if '\\' in target or any(ord(ch) < 32 for ch in target):
        return False
    parsed = urlsplit(target)
    if parsed.scheme == '' and parsed.netloc == '':
        return parsed.path.startswith('/') and not target.startswith('//')
    return parsed.scheme in {'http', 'https'} and parsed.netloc == request.host


def _csrf_enabled():
    return bool(current_app.config.get('CSRF_ENABLED'))


def _request_expects_json():
    accept = (request.headers.get('Accept') or '').lower()
    return request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'application/json' in accept


@bp.app_context_processor
def inject_csrf_token():
    return {'csrf_token': _get_csrf_token, 'csp_nonce': _get_script_nonce}


@bp.before_app_request
def protect_against_csrf():
    if not _csrf_enabled() or request.method not in {'POST', 'PUT', 'PATCH', 'DELETE'}:
        return None
    if request.endpoint in {None, 'static'}:
        return None

    token = request.headers.get('X-CSRFToken') or request.headers.get('X-CSRF-Token') or request.form.get('csrf_token')
    if token and secrets.compare_digest(str(token), str(session.get('_csrf_token') or '')):
        return None

    if _request_expects_json():
        return jsonify({'success': False, 'error': 'CSRF validation failed.'}), 400

    return Response('CSRF validation failed.', status=400)


@bp.after_app_request
def apply_security_headers(response):
    if not current_app.config.get('ENABLE_SECURITY_HEADERS', True):
        return response

    request_origin = request.headers.get('Origin')
    allowed_origins = {
        str(origin).strip()
        for origin in (current_app.config.get('CORS_ALLOWED_ORIGINS') or ())
        if str(origin).strip()
    }

    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.headers.setdefault('Cross-Origin-Opener-Policy', 'same-origin')
    response.headers.setdefault('Cross-Origin-Resource-Policy', 'same-origin')
    response.headers.setdefault('Content-Security-Policy', current_app.config['SECURITY_HEADERS_CSP'].format(nonce=_get_script_nonce()))
    if current_app.config.get('SECURITY_HEADERS_HSTS_ENABLED'):
        response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')

    if request_origin and request_origin in allowed_origins:
        response.headers['Access-Control-Allow-Origin'] = request_origin
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Vary'] = 'Origin'

    return response


def _start_authenticated_session(user):
    session.clear()
    session['user_id'] = user['id']
    session['email'] = user['email']
    session['full_name'] = user.get('full_name')
    session['username'] = user['storage_key']
    session['is_admin'] = bool(user.get('is_admin'))
    session['session_token'] = AuthService.create_session(user['id'])
    session.permanent = True


def normalize_rq_job_status(status):
    if hasattr(status, 'value'):
        return str(status.value or '').lower()
    return str(status or '').lower()


@bp.app_errorhandler(413)
def request_entity_too_large(_error):
    max_request_bytes = current_app.config.get('MAX_CONTENT_LENGTH') or 0
    readable_limit = ProjectService.format_bytes(max_request_bytes)
    message = (
        f'This upload is larger than the {readable_limit} request limit. '
        'Upload fewer files at once and try again.'
    )
    if _request_expects_json():
        response = jsonify({'success': False, 'error': message})
        response.status_code = 413
        response.headers['X-DxTonia-Error-Origin'] = 'app'
        return response
    target = request.referrer if _is_safe_redirect_target(request.referrer) else url_for('main.index')
    response = redirect(target)
    response.headers['X-DxTonia-Error-Origin'] = 'app'
    flash(message, 'danger')
    return response

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        user_id = session.get('user_id')
        email = session.get('email')
        storage_key = session.get('username')
        session_token = session.get('session_token')
        if not user_id or not email or not storage_key or not session_token:
            return redirect(url_for('main.login', next=request.url))

        user = AuthService.get_user_by_id(user_id)
        session_is_valid = AuthService.validate_session(user_id, session_token, touch=True)
        if not user or user.get('email') != email or user.get('storage_key') != storage_key or not session_is_valid:
            session.clear()
            flash('Please log in again.', 'warning')
            return redirect(url_for('main.login', next=request.url))
        session['full_name'] = user.get('full_name')
        session['is_admin'] = bool(user.get('is_admin'))
        return f(*args, **kwargs)
    return decorated_function


def admin_required(f):
    @wraps(f)
    @login_required
    def decorated_function(*args, **kwargs):
        if not session.get('is_admin'):
            flash('Administrator access is required.', 'warning')
            return redirect(url_for('main.index'))
        return f(*args, **kwargs)
    return decorated_function


def _run_readiness_checks():
    checks = {
        'database': {'ok': False},
        'redis': {
            'ok': False,
            'required': bool(current_app.config.get('HEALTHCHECK_REDIS_REQUIRED')),
        },
    }

    try:
        db_uri = current_app.config.get('SQLALCHEMY_DATABASE_URI', '')
        if db_uri.startswith('sqlite:///'):
            db_path = current_app.config.get('DATABASE_PATH')
            checks['database']['path'] = db_path
            checks['database']['ok'] = bool(db_path and os.path.exists(db_path))
            if not checks['database']['ok']:
                checks['database']['error'] = 'Database file is missing.'
        else:
            AuthService.list_users()
            checks['database']['ok'] = True
    except Exception as exc:  # pragma: no cover
        checks['database']['error'] = str(exc)

    redis_conn = None
    try:
        redis_conn = create_redis_connection(current_app.config['REDIS_URL'])
        redis_conn.ping()
        checks['redis']['ok'] = True
    except Exception as exc:
        checks['redis']['error'] = str(exc)
    finally:
        if redis_conn is not None:
            try:
                redis_conn.close()
            except Exception:
                pass

    ready = checks['database']['ok'] and (checks['redis']['ok'] or not checks['redis']['required'])
    return ready, checks


def _chunk_upload_size_bytes():
    return max(1, int(current_app.config.get('CHUNK_UPLOAD_BYTES', 8 * 1024 * 1024) or 8 * 1024 * 1024))


def _serialize_upload_manifest(manifest):
    if not manifest:
        return None
    total_chunks = int(manifest.get('total_chunks') or 0)
    uploaded_chunks = sorted(int(value) for value in (manifest.get('uploaded_chunks') or []))
    return {
        'uploadId': manifest.get('upload_id'),
        'filename': manifest.get('filename'),
        'fileSize': int(manifest.get('file_size') or 0),
        'chunkSize': int(manifest.get('chunk_size') or 0),
        'totalChunks': total_chunks,
        'uploadedChunks': uploaded_chunks,
        'uploadedChunkCount': len(uploaded_chunks),
        'status': manifest.get('status') or 'initialized',
        'completed': len(uploaded_chunks) == total_chunks and total_chunks > 0,
    }


@bp.route('/health')
def health():
    return jsonify({'status': 'ok'}), 200


@bp.route('/ready')
def ready():
    ready_state, checks = _run_readiness_checks()
    payload = {
        'status': 'ready' if ready_state else 'not_ready',
        'checks': checks,
    }
    return jsonify(payload), 200 if ready_state else 503

@bp.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form.get('email')
        password = request.form.get('password')
        try:
            user = AuthService.authenticate(email, password)
            _start_authenticated_session(user)
            ProjectService.log_operational_event(
                'auth_login_succeeded',
                user_id=user['id'],
                email=user['email'],
                user_storage_key=user['storage_key'],
                remote_addr=request.remote_addr,
            )
            flash(f'Logged in as {session["email"]}', 'success')
            next_page = request.args.get('next')
            default_endpoint = 'main.admin_dashboard' if session['is_admin'] else 'main.index'
            if _is_safe_redirect_target(next_page):
                return redirect(next_page)
            return redirect(url_for(default_endpoint))
        except ValueError as e:
            ProjectService.log_operational_event(
                'auth_login_failed',
                level='warning',
                email=(email or '').strip().lower(),
                remote_addr=request.remote_addr,
            )
            flash(str(e), 'danger')
    return render_template('auth/login.html')

@bp.route('/register', methods=['POST'])
def register():
    email = request.form.get('email')
    password = request.form.get('password')
    confirm_password = request.form.get('confirm_password')

    if password != confirm_password:
        flash('Passwords do not match', 'danger')
        return redirect(url_for('main.login'))

    try:
        user = AuthService.create_user(email, password)
        _start_authenticated_session(user)
        ProjectService.log_operational_event(
            'auth_registered',
            user_id=user['id'],
            email=user['email'],
            user_storage_key=user['storage_key'],
            remote_addr=request.remote_addr,
        )
        flash('Account created successfully', 'success')
        default_endpoint = 'main.admin_dashboard' if session['is_admin'] else 'main.index'
        return redirect(url_for(default_endpoint))
    except ValueError as e:
        flash(str(e), 'danger')
        return redirect(url_for('main.login'))

@bp.route('/logout', methods=['POST'])
def logout():
    if session.get('user_id'):
        ProjectService.log_operational_event(
            'auth_logout',
            user_id=session.get('user_id'),
            email=session.get('email'),
            user_storage_key=session.get('username'),
        )
    AuthService.revoke_session(session.get('session_token'))
    session.clear()
    flash('You have been logged out.', 'info')
    return redirect(url_for('main.login'))

@bp.route('/account/password', methods=['GET', 'POST'])
@login_required
def account_password():
    if request.method == 'POST':
        current_password = request.form.get('current_password')
        new_password = request.form.get('new_password')
        confirm_password = request.form.get('confirm_password')

        if new_password != confirm_password:
            flash('New passwords do not match', 'danger')
            return redirect(url_for('main.account_password'))

        try:
            updated_user = AuthService.change_password(session.get('user_id'), current_password, new_password)
            _start_authenticated_session(updated_user)
            ProjectService.log_operational_event(
                'auth_password_changed',
                user_id=updated_user['id'],
                email=updated_user['email'],
                user_storage_key=updated_user['storage_key'],
            )
            flash('Password updated successfully', 'success')
            return redirect(url_for('main.account_password'))
        except ValueError as e:
            flash(str(e), 'danger')

    return redirect(url_for('main.account_profile', section='security'))


def _user_has_active_workflow(username):
    return any(
        ProjectService.project_has_active_run(username, project['name'])
        for project in ProjectService.list_projects(username)
    )


@bp.route('/account/delete-data', methods=['POST'])
@login_required
def account_delete_data():
    username = session.get('username')
    user_id = session.get('user_id')
    if _user_has_active_workflow(username):
        flash('Stop any active workflow jobs before deleting your project data.', 'danger')
        return redirect(url_for('main.account_profile', section='security'))

    try:
        AuthService.delete_user_data(user_id)
        ProjectService._invalidate_project_summary_cache(username)
        ProjectService.log_operational_event(
            'user_self_delete_data',
            user_id=user_id,
            email=session.get('email'),
            user_storage_key=username,
        )
        flash('All of your project data, uploads, and results have been deleted.', 'success')
    except ValueError as e:
        flash(str(e), 'danger')
    return redirect(url_for('main.account_profile', section='security'))


@bp.route('/account/delete', methods=['POST'])
@login_required
def account_delete():
    if session.get('is_admin'):
        flash('Admin accounts cannot be deleted from self-service settings.', 'warning')
        return redirect(url_for('main.account_profile', section='security'))

    user_id = session.get('user_id')
    email = (session.get('email') or '').strip().lower()
    username = session.get('username')
    confirm_email = (request.form.get('confirm_email') or '').strip().lower()

    if not confirm_email or confirm_email != email:
        flash('Please type your account email address exactly to confirm deletion.', 'danger')
        return redirect(url_for('main.account_profile', section='security'))

    if _user_has_active_workflow(username):
        flash('Stop any active workflow jobs before deleting your account.', 'danger')
        return redirect(url_for('main.account_profile', section='security'))

    try:
        AuthService.delete_user(user_id)
        ProjectService._invalidate_project_summary_cache(username)
        ProjectService.log_operational_event(
            'user_self_delete_account',
            user_id=user_id,
            email=email,
            user_storage_key=username,
        )
        session.clear()
        flash('Your account and all stored project data have been deleted.', 'success')
        return redirect(url_for('main.login'))
    except ValueError as e:
        flash(str(e), 'danger')
        return redirect(url_for('main.account_profile', section='security'))


@bp.route('/account/profile', methods=['GET', 'POST'])
@login_required
def account_profile():
    user = AuthService.get_user_by_id(session.get('user_id'))
    if not user:
        session.clear()
        flash('Please log in again.', 'warning')
        return redirect(url_for('main.login'))

    active_section = request.args.get('section') or 'profile'

    if request.method == 'POST':
        form_name = request.form.get('form_name')

        if form_name == 'profile':
            try:
                user = AuthService.update_profile(session.get('user_id'), request.form.get('full_name'))
                session['full_name'] = user.get('full_name')
                flash('Profile updated successfully.', 'success')
                return redirect(url_for('main.account_profile', section='profile'))
            except ValueError as e:
                flash(str(e), 'danger')
                active_section = 'profile'

        elif form_name == 'password':
            current_password = request.form.get('current_password')
            new_password = request.form.get('new_password')
            confirm_password = request.form.get('confirm_password')

            if new_password != confirm_password:
                flash('New passwords do not match', 'danger')
                return redirect(url_for('main.account_profile', section='security'))

            try:
                updated_user = AuthService.change_password(session.get('user_id'), current_password, new_password)
                _start_authenticated_session(updated_user)
                ProjectService.log_operational_event(
                    'auth_password_changed',
                    user_id=updated_user['id'],
                    email=updated_user['email'],
                    user_storage_key=updated_user['storage_key'],
                )
                flash('Password updated successfully', 'success')
                return redirect(url_for('main.account_profile', section='security'))
            except ValueError as e:
                flash(str(e), 'danger')
                active_section = 'security'

    quota = ProjectService.get_user_quota_summary(session['username'])
    quota_view = {
        **quota,
        'storage_usage_label': ProjectService.format_bytes(quota['storage_usage_bytes']),
        'storage_limit_label': ProjectService.format_bytes(quota['storage_limit_bytes']),
        'remaining_storage_label': ProjectService.format_bytes(quota['remaining_storage_bytes']),
        'max_upload_label': ProjectService.format_bytes(current_app.config.get('MAX_UPLOAD_BYTES_PER_FILE') or 0),
        'max_request_label': ProjectService.format_bytes(current_app.config.get('MAX_CONTENT_LENGTH') or 0),
        'storage_fill_pct': 0 if quota['storage_limit_bytes'] <= 0 else min(
            100,
            round((quota['storage_usage_bytes'] / quota['storage_limit_bytes']) * 100, 1)
        ),
    }

    return render_template(
        'auth/profile.html',
        user=user,
        quota=quota_view,
        active_section=active_section,
        admin_mode=bool(session.get('is_admin')),
        page_scroll=True,
    )

@bp.route('/')
@login_required
def index():
    if session.get('is_admin'):
        return redirect(url_for('main.admin_dashboard'))

    page_size_options = tuple(current_app.config.get('HOME_PROJECTS_PAGE_SIZE_OPTIONS', (6, 9, 12, 24)) or (6, 9, 12, 24))
    default_page_size = current_app.config.get('HOME_PROJECTS_DEFAULT_PAGE_SIZE', page_size_options[0] if page_size_options else 6)
    search_query = (request.args.get('q') or '').strip()
    sort_key = request.args.get('sort', 'recent_desc')
    page_size = _request_int_arg('page_size', default_page_size, minimum=1, allowed_values=page_size_options)
    current_page = _request_int_arg('page', 1, minimum=1)

    filtered_projects = ProjectService.list_project_summaries(session['username'])
    if search_query:
        lowered_query = search_query.lower()
        filtered_projects = [
            project for project in filtered_projects
            if lowered_query in (project.get('name') or '').lower()
            or lowered_query in (project.get('description') or '').lower()
        ]
    filtered_projects = _sort_project_summaries(filtered_projects, sort_key)

    total_projects = len(filtered_projects)
    total_pages = max(1, math.ceil(total_projects / page_size)) if page_size else 1
    if current_page > total_pages:
        current_page = total_pages

    start_index = (current_page - 1) * page_size
    end_index = start_index + page_size
    projects = filtered_projects[start_index:end_index]

    return render_template(
        'index.html',
        projects=projects,
        project_page_size_options=page_size_options,
        default_project_page_size=default_page_size,
        selected_project_page_size=page_size,
        project_search_query=search_query,
        project_sort=sort_key,
        project_total_count=total_projects,
        project_current_page=current_page,
        project_total_pages=total_pages,
        project_page_start=(start_index + 1) if total_projects else 0,
        project_page_end=min(end_index, total_projects),
    )


@bp.route('/admin')
@admin_required
def admin_dashboard():
    users = []
    active_projects = []
    recent_projects = []
    session_metrics = AuthService.get_session_activity_metrics()
    user_activity_by_user_id = session_metrics.get('user_activity_by_user_id') or {}
    totals = {
        'user_count': 0,
        'active_user_count': session_metrics.get('active_user_count', 0),
        'active_session_count': session_metrics.get('active_session_count', 0),
        'recent_login_count': session_metrics.get('recent_login_count', 0),
        'project_count': 0,
        'active_run_count': 0,
        'failed_project_count': 0,
    }

    for user in AuthService.list_users():
        projects = ProjectService.list_project_summaries(user['storage_key'])
        projects = sorted(
            projects,
            key=lambda project: project.get('last_update') or project.get('created_at') or '',
            reverse=True,
        )

        active_run_count = 0
        failed_project_count = 0
        user_activity = user_activity_by_user_id.get(user['id']) or {}
        latest_activity = max(
            user.get('updated_at') or '',
            user_activity.get('latest_seen_at') or '',
            user_activity.get('latest_login_at') or '',
        )

        for project in projects:
            active_run = project.get('workflow_state', {}).get('active_run') or {}
            active_status = ProjectService._normalize_workflow_status(active_run.get('status'))
            if active_status in ('queued', 'running'):
                active_run_count += 1
                active_projects.append({
                    'user_id': user['id'],
                    'user_email': user['email'],
                    'project_name': project.get('name'),
                    'status_label': project.get('status_label'),
                    'status_variant': project.get('status_variant'),
                    'step': active_run.get('step'),
                    'job_status': active_status,
                    'updated_at': project.get('last_update') or project.get('created_at'),
                })
            if project.get('status_key') == 'analysis_failed':
                failed_project_count += 1
            latest_activity = max(latest_activity or '', project.get('last_update') or project.get('created_at') or '')
            recent_projects.append({
                'user_id': user['id'],
                'user_email': user['email'],
                'project_name': project.get('name'),
                'status_label': project.get('status_label'),
                'status_variant': project.get('status_variant'),
                'updated_at': project.get('last_update') or project.get('created_at'),
                'video_count': project.get('video_count', 0),
            })

        quota = ProjectService.get_user_quota_summary(user['storage_key'])

        users.append({
            **user,
            'quota': quota,
            'storage_usage_label': ProjectService.format_bytes(quota['storage_usage_bytes']),
            'storage_limit_label': ProjectService.format_bytes(quota['storage_limit_bytes']),
            'storage_fill_pct': 0 if quota['storage_limit_bytes'] <= 0 else min(
                100,
                round((quota['storage_usage_bytes'] / quota['storage_limit_bytes']) * 100, 1)
            ),
            'projects': projects,
            'project_count': len(projects),
            'active_run_count': active_run_count,
            'active_session_count': user_activity.get('active_session_count', 0),
            'recent_login_count': user_activity.get('recent_login_count', 0),
            'latest_login_at': user_activity.get('latest_login_at'),
            'latest_seen_at': user_activity.get('latest_seen_at'),
            'failed_project_count': failed_project_count,
            'latest_activity': latest_activity,
        })

        totals['user_count'] += 1
        totals['project_count'] += len(projects)
        totals['active_run_count'] += active_run_count
        totals['failed_project_count'] += failed_project_count

    users = sorted(users, key=lambda user: user.get('latest_activity') or '', reverse=True)
    active_projects = sorted(active_projects, key=lambda project: project.get('updated_at') or '', reverse=True)
    recent_projects = sorted(recent_projects, key=lambda project: project.get('updated_at') or '', reverse=True)
    operational_metrics = _build_admin_operational_metrics(users)
    backup_state = _build_admin_backup_state()

    return render_template(
        'admin/dashboard.html',
        users=users,
        totals=totals,
        active_projects=active_projects[:8],
        recent_projects=recent_projects[:10],
        operational_metrics=operational_metrics,
        session_metrics=session_metrics,
        backup_state=backup_state,
        admin_mode=True,
    )


def _user_has_active_runs(storage_key):
    for project in ProjectService.list_project_summaries(storage_key):
        active_run = project.get('workflow_state', {}).get('active_run') or {}
        if ProjectService._normalize_workflow_status(active_run.get('status')) in ('queued', 'running'):
            return True
    return False


@bp.route('/admin/backups/create', methods=['POST'])
@admin_required
def admin_create_backup():
    admin_email = session.get('email') or 'unknown-admin'
    try:
        report = run_backup(current_app.config)
        backup_name = Path(report['backup_dir']).name
        _record_admin_backup_activity(
            'create',
            summary=f'Created backup {backup_name}',
            admin_email=admin_email,
            backup_name=backup_name,
            details=f"Pruned {len(report.get('pruned_backups') or [])} older backups.",
        )
        ProjectService.log_operational_event(
            'admin_backup_create',
            admin_email=admin_email,
            backup_name=backup_name,
            pruned_backup_count=len(report.get('pruned_backups') or []),
        )
        flash(f'Created backup {Path(report["backup_dir"]).name}.', 'success')
    except Exception as exc:
        _record_admin_backup_activity(
            'create_failed',
            summary='Backup creation failed',
            admin_email=admin_email,
            details=str(exc),
        )
        flash(f'Unable to create backup: {exc}', 'danger')
    return redirect(url_for('main.admin_dashboard') + '#backup-operations')


@bp.route('/admin/backups/<backup_name>/manifest')
@admin_required
def admin_backup_manifest(backup_name):
    selected_backup = _find_admin_backup(backup_name)
    if selected_backup is None:
        flash('Selected backup was not found.', 'danger')
        return redirect(url_for('main.admin_dashboard') + '#backup-operations')

    response = Response(
        json.dumps(selected_backup.get('manifest') or {}, indent=2) + '\n',
        mimetype='application/json',
    )
    if request.args.get('download') == '1':
        response.headers['Content-Disposition'] = f'attachment; filename="{backup_name}-manifest.json"'
    return response


@bp.route('/admin/backups/restore', methods=['POST'])
@admin_required
def admin_restore_backup():
    admin_email = session.get('email') or 'unknown-admin'
    requested_backup = (request.form.get('backup_name') or '').strip()
    confirmation = (request.form.get('confirm_backup_name') or '').strip()
    confirm_stack_stopped = request.form.get('confirm_stack_stopped') == 'yes'
    confirm_overwrite = request.form.get('confirm_overwrite') == 'yes'
    if not requested_backup:
        flash('Select a backup to restore.', 'warning')
        return redirect(url_for('main.admin_dashboard') + '#backup-operations')
    if confirmation != requested_backup:
        flash('Type the exact backup name before restoring.', 'warning')
        return redirect(url_for('main.admin_dashboard') + '#backup-operations')
    if not confirm_stack_stopped or not confirm_overwrite:
        flash('Confirm that the stack is stopped and that restore will overwrite live data before continuing.', 'warning')
        return redirect(url_for('main.admin_dashboard') + '#backup-operations')

    selected_backup = _find_admin_backup(requested_backup)
    if selected_backup is None:
        flash('Selected backup was not found.', 'danger')
        return redirect(url_for('main.admin_dashboard') + '#backup-operations')

    try:
        db.session.remove()
        db.engine.dispose()
        report = run_restore(
            current_app.config,
            backup_dir=Path(selected_backup['backup_dir']),
            force=True,
        )
        restored_roots = ', '.join(item.get('name') for item in (report.get('restored_items') or []) if item.get('name'))
        restored_backup_name = Path(report['backup_dir']).name
        _record_admin_backup_activity(
            'restore',
            summary=f'Restored backup {restored_backup_name}',
            admin_email=admin_email,
            backup_name=restored_backup_name,
            details=restored_roots or 'no roots restored',
        )
        ProjectService.log_operational_event(
            'admin_backup_restore',
            admin_email=admin_email,
            backup_name=restored_backup_name,
            restored_roots=restored_roots or 'no roots restored',
        )
        flash(
            f'Restored backup {Path(report["backup_dir"]).name} ({restored_roots or "no roots restored"}). If your session was not present in the restored database, please log in again.',
            'success',
        )
    except Exception as exc:
        _record_admin_backup_activity(
            'restore_failed',
            summary=f'Restore failed for {requested_backup or "selected backup"}',
            admin_email=admin_email,
            backup_name=requested_backup or None,
            details=str(exc),
        )
        flash(f'Unable to restore backup: {exc}', 'danger')
    return redirect(url_for('main.admin_dashboard') + '#backup-operations')


def _build_admin_project_detail_url(user_id, project_name):
    if not user_id or not project_name:
        return None
    return url_for('main.admin_project_detail', user_id=user_id, name=project_name)


def _normalize_alert_severity(severity):
    return severity if severity in {'warning', 'critical'} else 'warning'


def _config_int(name, default):
    value = current_app.config.get(name)
    if value in (None, ''):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _request_int_arg(name, default, minimum=None, allowed_values=None):
    value = request.args.get(name, default)
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    if minimum is not None:
        parsed = max(minimum, parsed)
    if allowed_values is not None and parsed not in allowed_values:
        return default
    return parsed


def _sort_project_summaries(projects, sort_key):
    normalized_sort = sort_key if sort_key in {
        'recent_desc',
        'created_desc',
        'name_asc',
        'name_desc',
        'videos_desc',
        'videos_asc',
    } else 'recent_desc'

    if normalized_sort == 'name_asc':
        return sorted(projects, key=lambda project: (project.get('name') or '').lower())
    if normalized_sort == 'name_desc':
        return sorted(projects, key=lambda project: (project.get('name') or '').lower(), reverse=True)
    if normalized_sort == 'videos_desc':
        return sorted(
            projects,
            key=lambda project: (int(project.get('video_count') or 0), project.get('last_update') or project.get('created_at') or ''),
            reverse=True,
        )
    if normalized_sort == 'videos_asc':
        return sorted(
            projects,
            key=lambda project: (int(project.get('video_count') or 0), (project.get('name') or '').lower()),
        )
    if normalized_sort == 'created_desc':
        return sorted(projects, key=lambda project: project.get('created_at') or '', reverse=True)
    return sorted(
        projects,
        key=lambda project: project.get('last_update') or project.get('created_at') or '',
        reverse=True,
    )


def _build_log_view(username, project_name, max_lines):
    log_excerpt = ProjectService.get_log_excerpt(username, project_name, max_lines=max_lines)
    return {
        'lines': log_excerpt.get('lines', []),
        'shown_lines': log_excerpt.get('shown_lines', 0),
        'omitted_lines': log_excerpt.get('omitted_lines', 0),
        'total_lines': log_excerpt.get('total_lines', 0),
        'is_truncated': bool(log_excerpt.get('is_truncated')),
    }


def _build_admin_backup_state():
    backup_root = Path(current_app.config['BACKUP_ROOT'])
    prefix = current_app.config.get('BACKUP_NAME_PREFIX') or 'dxtonia-backup'
    backups = list_backups(backup_root, prefix=prefix)
    retention_count = int(current_app.config.get('BACKUP_RETENTION_COUNT', 7))
    for backup in backups:
        backup['total_size_label'] = ProjectService.format_bytes(backup.get('total_size_bytes') or 0)
        copied_item_names = backup.get('copied_item_names') or []
        backup['copied_item_summary'] = ', '.join(copied_item_names) if copied_item_names else 'No copied roots recorded'

    next_prune_count = max(0, (len(backups) + 1) - retention_count)
    next_pruned_backup_names = [
        backup.get('backup_name')
        for backup in backups[-next_prune_count:]
        if backup.get('backup_name')
    ] if next_prune_count else []

    recent_activity = []
    for backup in backups[:6]:
        backup_name = backup.get('backup_name') or 'unknown-backup'
        created_at = backup.get('created_at') or 'Unknown'
        recent_activity.append({
            'event_type': 'created',
            'title': f'Created {backup_name}',
            'timestamp': created_at,
            'details': backup.get('copied_item_summary') or 'No copied roots recorded',
        })
        manifest = backup.get('manifest') or {}
        for pruned_name in manifest.get('pruned_backups') or []:
            recent_activity.append({
                'event_type': 'pruned',
                'title': f'Pruned {pruned_name}',
                'timestamp': created_at,
                'details': f'Pruned during creation of {backup_name}',
            })

    schedule_log_path = get_schedule_log_path(current_app.config)
    schedule_log_view = {
        'path': str(schedule_log_path),
        'exists': schedule_log_path.is_file(),
        'modified_at': None,
        'modified_age_seconds': None,
        'lines': [],
        'shown_lines': 0,
        'omitted_lines': 0,
        'is_truncated': False,
        'latest_run_status': 'unknown',
        'latest_run_label': 'No scheduled run detected yet.',
        'latest_run_detail': None,
    }
    if schedule_log_path.is_file():
        try:
            log_lines = schedule_log_path.read_text(encoding='utf-8').splitlines()
        except OSError:
            log_lines = []
        modified_timestamp = schedule_log_path.stat().st_mtime
        shown_lines = log_lines[-8:]
        latest_run_status = 'unknown'
        latest_run_label = 'Scheduler log found, but no completed backup run was detected yet.'
        latest_run_detail = None
        for line in reversed(log_lines):
            normalized_line = (line or '').strip()
            lowered_line = normalized_line.lower()
            if not normalized_line:
                continue
            if normalized_line.startswith('Created backup:'):
                latest_run_status = 'success'
                latest_run_label = 'Latest scheduled backup completed successfully.'
                latest_run_detail = normalized_line
                break
            if 'traceback' in lowered_line or 'error' in lowered_line or 'unable' in lowered_line or 'exception' in lowered_line:
                latest_run_status = 'failure'
                latest_run_label = 'Latest scheduled backup appears to have failed.'
                latest_run_detail = normalized_line
                break
        schedule_log_view.update({
            'modified_at': datetime.fromtimestamp(modified_timestamp).isoformat(timespec='seconds'),
            'modified_age_seconds': max(0, time.time() - modified_timestamp),
            'lines': shown_lines,
            'shown_lines': len(shown_lines),
            'omitted_lines': max(0, len(log_lines) - len(shown_lines)),
            'is_truncated': len(log_lines) > len(shown_lines),
            'latest_run_status': latest_run_status,
            'latest_run_label': latest_run_label,
            'latest_run_detail': latest_run_detail,
        })

    schedule = build_schedule_summary(current_app.config)
    schedule_health = None
    if schedule['enabled']:
        max_age_seconds = max(60, int(current_app.config.get('BACKUP_SCHEDULE_MAX_AGE_SECONDS', 36 * 60 * 60)))
        modified_age_seconds = schedule_log_view.get('modified_age_seconds')
        if schedule_log_view.get('latest_run_status') == 'failure':
            schedule_health = {
                'severity': 'danger',
                'title': 'Scheduled backups need attention.',
                'message': 'The latest scheduled backup appears to have failed. Review the scheduler log and fix the underlying issue before the next run.',
            }
        elif schedule_log_view.get('latest_run_status') != 'success':
            schedule_health = {
                'severity': 'warning',
                'title': 'No successful scheduled backup detected yet.',
                'message': 'Scheduling is enabled, but the scheduler log does not show a successful backup run yet. Confirm cron or the systemd timer is installed and running.',
            }
        elif modified_age_seconds is not None and modified_age_seconds > max_age_seconds:
            schedule_health = {
                'severity': 'warning',
                'title': 'Scheduled backups look stale.',
                'message': f'The scheduler log has not recorded a recent successful run within the last {_format_alert_age_label(max_age_seconds)}. Confirm the schedule is still active.',
            }

    return {
        'backup_root': str(backup_root),
        'retention_count': retention_count,
        'name_prefix': prefix,
        'backups': backups,
        'latest_backup': backups[0] if backups else None,
        'next_pruned_backup_names': next_pruned_backup_names,
        'schedule': schedule,
        'schedule_health': schedule_health,
        'admin_actions': _load_admin_backup_activity_entries(limit=8),
        'recent_activity': recent_activity[:8],
        'schedule_log': schedule_log_view,
    }


def _get_admin_backup_activity_log_path():
    configured_path = current_app.config.get('BACKUP_ACTIVITY_LOG_PATH')
    if configured_path:
        return Path(configured_path)
    return Path(current_app.config['INSTANCE_FOLDER']) / 'admin-backup-activity.json'


def _load_admin_backup_activity_entries(limit=None):
    log_path = _get_admin_backup_activity_log_path()
    raw_entries = ProjectService._read_json_file(str(log_path), default=[])
    if not isinstance(raw_entries, list):
        raw_entries = []

    entries = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        entries.append({
            'timestamp': entry.get('timestamp'),
            'action': entry.get('action'),
            'summary': entry.get('summary'),
            'admin_email': entry.get('admin_email'),
            'backup_name': entry.get('backup_name'),
            'details': entry.get('details'),
        })

    activity_log = deque(entries[:12], maxlen=12)
    current_app.config['_ADMIN_BACKUP_ACTIVITY_LOG'] = activity_log
    visible_entries = list(activity_log)
    return visible_entries[:limit] if limit is not None else visible_entries


def _record_admin_backup_activity(action, *, summary, admin_email=None, backup_name=None, details=None):
    activity_log = current_app.config.get('_ADMIN_BACKUP_ACTIVITY_LOG')
    if not isinstance(activity_log, deque):
        _load_admin_backup_activity_entries()
        activity_log = current_app.config.get('_ADMIN_BACKUP_ACTIVITY_LOG')
    if not isinstance(activity_log, deque):
        activity_log = deque(maxlen=12)
        current_app.config['_ADMIN_BACKUP_ACTIVITY_LOG'] = activity_log

    activity_log.appendleft({
        'timestamp': datetime.now().isoformat(timespec='seconds'),
        'action': action,
        'summary': summary,
        'admin_email': admin_email,
        'backup_name': backup_name,
        'details': details,
    })
    ProjectService._write_json_file(str(_get_admin_backup_activity_log_path()), list(activity_log), indent=2)


def _find_admin_backup(backup_name):
    if not backup_name:
        return None
    backup_state = _build_admin_backup_state()
    return next((item for item in backup_state['backups'] if item.get('backup_name') == backup_name), None)


def _format_alert_age_label(age_seconds):
    if age_seconds is None:
        return 'unknown age'
    age_seconds = max(0, int(round(age_seconds)))
    if age_seconds < 60:
        return f'{age_seconds}s'
    if age_seconds < 3600:
        return f'{round(age_seconds / 60.0, 1)}m'
    return f'{round(age_seconds / 3600.0, 1)}h'


def _build_operational_alert(
    *,
    alert_type,
    severity,
    title,
    message,
    recommendation,
    fingerprint_suffix='global',
    detail_url=None,
    **details,
):
    severity = _normalize_alert_severity(severity)
    return {
        'alert_type': alert_type,
        'severity': severity,
        'title': title,
        'message': message,
        'recommendation': recommendation,
        'detail_url': detail_url,
        'fingerprint': f'{alert_type}:{fingerprint_suffix}',
        **{key: value for key, value in details.items() if value is not None},
    }


def _append_threshold_alert(alerts, *, value, warning_threshold, critical_threshold, build_alert):
    if value is None:
        return
    severity = None
    if critical_threshold is not None and value >= critical_threshold:
        severity = 'critical'
    elif warning_threshold is not None and value >= warning_threshold:
        severity = 'warning'
    if severity:
        alerts.append(build_alert(severity))


def _emit_admin_operational_alerts(alerts):
    cooldown_seconds = _config_int('OPERATIONAL_ALERT_NOTIFICATION_COOLDOWN_SECONDS', 900)
    alert_state = current_app.config.setdefault('_ACTIVE_OPERATIONAL_ALERTS', {})
    active_fingerprints = set()
    now = time.time()

    for alert in alerts:
        fingerprint = alert.get('fingerprint')
        if not fingerprint:
            continue
        active_fingerprints.add(fingerprint)
        prior = alert_state.get(fingerprint) or {}
        severity = _normalize_alert_severity(alert.get('severity'))
        should_emit = False
        if not prior:
            should_emit = True
        elif prior.get('severity') != severity or prior.get('message') != alert.get('message'):
            should_emit = True
        elif now - float(prior.get('last_emitted_at') or 0) >= cooldown_seconds:
            should_emit = True

        alert_state[fingerprint] = {
            'severity': severity,
            'message': alert.get('message'),
            'last_seen_at': now,
            'last_emitted_at': float(prior.get('last_emitted_at') or 0),
        }

        if not should_emit:
            continue

        log_level = 'error' if severity == 'critical' else 'warning'
        ProjectService.log_operational_event(
            'admin_operational_alert',
            level=log_level,
            alert_type=alert.get('alert_type'),
            severity=severity,
            fingerprint=fingerprint,
            title=alert.get('title'),
            message=alert.get('message'),
            recommendation=alert.get('recommendation'),
            project=alert.get('project_name'),
            step=alert.get('step'),
            user_email=alert.get('user_email'),
            user_id=alert.get('user_id'),
            queue_depth=alert.get('queue_depth'),
            queued_age_seconds=alert.get('queued_age_seconds'),
            recent_failure_count=alert.get('recent_failure_count'),
            window_seconds=alert.get('window_seconds'),
        )
        alert_state[fingerprint]['last_emitted_at'] = now

        monitoring.capture_message_with_context(
            f'Admin operational alert: {alert.get("title")}',
            level='error' if severity == 'critical' else 'warning',
            tags={
                'alert_type': alert.get('alert_type'),
                'severity': severity,
                'project': alert.get('project_name'),
                'step': alert.get('step'),
            },
            contexts={
                'operational_alert': {
                    'title': alert.get('title'),
                    'message': alert.get('message'),
                    'recommendation': alert.get('recommendation'),
                    'detail_url': alert.get('detail_url'),
                }
            },
            extras={
                'alert': alert,
            },
        )

    current_app.config['_ACTIVE_OPERATIONAL_ALERTS'] = {
        fingerprint: state
        for fingerprint, state in alert_state.items()
        if fingerprint in active_fingerprints
    }


def _build_admin_operational_alerts(metrics):
    alerts = []
    queue_depth = metrics.get('queue_depth')
    warning_queue_depth = _config_int('OPERATIONAL_ALERT_QUEUE_DEPTH_WARNING', 5)
    critical_queue_depth = _config_int('OPERATIONAL_ALERT_QUEUE_DEPTH_CRITICAL', 10)
    warning_queued_age = _config_int('OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_WARNING_SECONDS', 900)
    critical_queued_age = _config_int('OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_CRITICAL_SECONDS', 1800)
    failure_window_seconds = _config_int('OPERATIONAL_ALERT_RECENT_FAILURE_WINDOW_SECONDS', 3600)
    warning_failure_count = _config_int('OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_WARNING', 3)
    critical_failure_count = _config_int('OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_CRITICAL', 5)

    _append_threshold_alert(
        alerts,
        value=queue_depth,
        warning_threshold=warning_queue_depth,
        critical_threshold=critical_queue_depth,
        build_alert=lambda severity: _build_operational_alert(
            alert_type='queue_backlog',
            severity=severity,
            title='Queue backlog is growing',
            message=f'Queue depth is {queue_depth}, above the {severity} threshold.',
            recommendation='Confirm the worker is running and clear any stale blocked projects if the queue does not drain.',
            queue_depth=queue_depth,
            threshold=critical_queue_depth if severity == 'critical' else warning_queue_depth,
            detail_url=url_for('main.admin_dashboard') + '#operational-alerts',
        ),
    )

    oldest_queued_run = metrics.get('oldest_queued_run') or {}
    queued_age_seconds = oldest_queued_run.get('age_seconds')
    _append_threshold_alert(
        alerts,
        value=queued_age_seconds,
        warning_threshold=warning_queued_age,
        critical_threshold=critical_queued_age,
        build_alert=lambda severity: _build_operational_alert(
            alert_type='oldest_queued_run',
            severity=severity,
            title='Queued work is not starting',
            message=(
                f"Project {oldest_queued_run.get('project_name') or 'unknown'} has been queued for "
                f"{_format_alert_age_label(queued_age_seconds)}, above the {severity} threshold."
            ),
            recommendation='Inspect the project and verify the worker can pick up jobs from Redis.',
            fingerprint_suffix=oldest_queued_run.get('job_id') or oldest_queued_run.get('project_name') or 'global',
            detail_url=oldest_queued_run.get('detail_url'),
            queued_age_seconds=queued_age_seconds,
            project_name=oldest_queued_run.get('project_name'),
            user_email=oldest_queued_run.get('user_email'),
            user_id=oldest_queued_run.get('user_id'),
            step=oldest_queued_run.get('step'),
            threshold=critical_queued_age if severity == 'critical' else warning_queued_age,
        ),
    )

    recent_failure_count = metrics.get('recent_failure_count_in_window')
    _append_threshold_alert(
        alerts,
        value=recent_failure_count,
        warning_threshold=warning_failure_count,
        critical_threshold=critical_failure_count,
        build_alert=lambda severity: _build_operational_alert(
            alert_type='recent_failures',
            severity=severity,
            title='Failures are repeating',
            message=(
                f'{recent_failure_count} workflow failures were recorded in the last '
                f'{_format_alert_age_label(failure_window_seconds)}, above the {severity} threshold.'
            ),
            recommendation='Review recent failures and inspect the affected project details for repeated step errors.',
            fingerprint_suffix='window',
            detail_url=(metrics.get('recent_failures') or [{}])[0].get('detail_url') or (url_for('main.admin_dashboard') + '#recent-failures'),
            recent_failure_count=recent_failure_count,
            window_seconds=failure_window_seconds,
            affected_project_count=len({
                (failure.get('user_id'), failure.get('project_name'))
                for failure in metrics.get('recent_failures_in_window') or []
            }),
            threshold=critical_failure_count if severity == 'critical' else warning_failure_count,
        ),
    )

    alerts.sort(key=lambda item: (0 if item.get('severity') == 'critical' else 1, item.get('title') or ''))
    return alerts


def _build_admin_operational_metrics(users):
    from app.queue import get_queue

    metrics = {
        'queue_depth': None,
        'queue_available': True,
        'active_runs_by_step': {},
        'recent_failures': [],
        'recent_failures_in_window': [],
        'recent_failure_count_in_window': 0,
        'step_duration_summaries': [],
        'oldest_queued_run': None,
        'alerts': [],
        'thresholds': {
            'queue_depth_warning': _config_int('OPERATIONAL_ALERT_QUEUE_DEPTH_WARNING', 5),
            'queue_depth_critical': _config_int('OPERATIONAL_ALERT_QUEUE_DEPTH_CRITICAL', 10),
            'oldest_queued_age_warning_seconds': _config_int('OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_WARNING_SECONDS', 900),
            'oldest_queued_age_critical_seconds': _config_int('OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_CRITICAL_SECONDS', 1800),
            'recent_failure_window_seconds': _config_int('OPERATIONAL_ALERT_RECENT_FAILURE_WINDOW_SECONDS', 3600),
            'recent_failure_count_warning': _config_int('OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_WARNING', 3),
            'recent_failure_count_critical': _config_int('OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_CRITICAL', 5),
        },
    }

    admin_queue = None
    try:
        admin_queue = get_queue()
        metrics['queue_depth'] = admin_queue.count
    except Exception:
        metrics['queue_available'] = False
    finally:
        if admin_queue is not None and getattr(admin_queue, 'connection', None) is not None:
            try:
                admin_queue.connection.close()
            except Exception:
                pass

    duration_totals = {}
    queued_runs = []
    failure_window_seconds = _config_int('OPERATIONAL_ALERT_RECENT_FAILURE_WINDOW_SECONDS', 3600)
    now = datetime.now()

    def merge_duration(step_name, status, duration_seconds, finished_at=None):
        if duration_seconds is None or status not in ('completed', 'failed', 'cancelled'):
            return
        bucket = duration_totals.setdefault(step_name, {
            'step': step_name,
            'run_count': 0,
            'total_seconds': 0.0,
            'latest_seconds': None,
            'latest_finished_at': None,
        })
        bucket['run_count'] += 1
        bucket['total_seconds'] += duration_seconds
        latest_finished_at = finished_at or ''
        if latest_finished_at >= (bucket['latest_finished_at'] or ''):
            bucket['latest_finished_at'] = latest_finished_at
            bucket['latest_seconds'] = duration_seconds

    for user in users:
        for project in user.get('projects', []):
            workflow_state = project.get('workflow_state') or {}
            active_run = workflow_state.get('active_run') or {}
            summary = workflow_state.get('workflow_summary') or {}
            active_status = ProjectService._normalize_workflow_status(active_run.get('status'))
            if active_status in ('queued', 'running'):
                step_name = active_run.get('step') or 'unknown'
                metrics['active_runs_by_step'][step_name] = metrics['active_runs_by_step'].get(step_name, 0) + 1
                if active_status == 'queued':
                    queued_at = active_run.get('queued_at')
                    queued_datetime = ProjectService._parse_iso_timestamp(queued_at)
                    age_seconds = None
                    if queued_datetime:
                        age_seconds = max(0.0, round((now - queued_datetime).total_seconds(), 3))
                    queued_runs.append({
                        'user_id': user.get('id'),
                        'user_email': user.get('email'),
                        'project_name': project.get('name'),
                        'step': step_name,
                        'job_id': active_run.get('job_id'),
                        'queued_at': queued_at,
                        'age_seconds': age_seconds,
                        'detail_url': _build_admin_project_detail_url(user.get('id'), project.get('name')),
                    })

            for step_name, step_stats in (summary.get('step_stats') or {}).items():
                for status, count in (step_stats.get('status_counts') or {}).items():
                    if ProjectService._normalize_workflow_status(status) == 'failed':
                        # Archived failure counts are represented through recent_failures cards, not a separate counter here.
                        pass
                archived_count = int(step_stats.get('duration_run_count') or 0)
                if archived_count > 0:
                    bucket = duration_totals.setdefault(step_name, {
                        'step': step_name,
                        'run_count': 0,
                        'total_seconds': 0.0,
                        'latest_seconds': None,
                        'latest_finished_at': None,
                    })
                    bucket['run_count'] += archived_count
                    bucket['total_seconds'] += float(step_stats.get('duration_total_seconds') or 0.0)
                    latest_finished_at = step_stats.get('latest_finished_at') or ''
                    if latest_finished_at >= (bucket['latest_finished_at'] or ''):
                        bucket['latest_finished_at'] = latest_finished_at
                        bucket['latest_seconds'] = step_stats.get('latest_duration_seconds')

            for failure in (summary.get('recent_failures') or []):
                metrics['recent_failures'].append({
                    'user_id': user.get('id'),
                    'user_email': user.get('email'),
                    'project_name': project.get('name'),
                    'step': failure.get('step') or 'unknown',
                    'job_id': failure.get('job_id'),
                    'finished_at': failure.get('finished_at'),
                    'error_category': failure.get('error_category') or 'unknown',
                    'detail_url': _build_admin_project_detail_url(user.get('id'), project.get('name')),
                })

            for run in (workflow_state.get('run_history') or []):
                status = ProjectService._normalize_workflow_status(run.get('status'))
                step_name = run.get('step') or 'unknown'
                duration_seconds = ProjectService._calculate_duration_seconds(run.get('started_at'), run.get('finished_at'))

                if status == 'failed':
                    metrics['recent_failures'].append({
                        'user_id': user.get('id'),
                        'user_email': user.get('email'),
                        'project_name': project.get('name'),
                        'step': step_name,
                        'job_id': run.get('job_id') or run.get('run_id'),
                        'finished_at': run.get('finished_at') or run.get('started_at') or run.get('queued_at'),
                        'error_category': run.get('error_category') or 'unknown',
                        'detail_url': _build_admin_project_detail_url(user.get('id'), project.get('name')),
                    })

                merge_duration(step_name, status, duration_seconds, run.get('finished_at'))

    deduped_failures = {}
    for failure in metrics['recent_failures']:
        key = (failure.get('project_name'), failure.get('step'), failure.get('job_id'), failure.get('finished_at'))
        deduped_failures[key] = failure
    metrics['recent_failures'] = sorted(
        deduped_failures.values(),
        key=lambda item: item.get('finished_at') or '',
        reverse=True,
    )[:6]
    metrics['recent_failures_in_window'] = []
    for failure in deduped_failures.values():
        finished_at = ProjectService._parse_iso_timestamp(failure.get('finished_at'))
        if not finished_at:
            continue
        if (now - finished_at).total_seconds() <= failure_window_seconds:
            metrics['recent_failures_in_window'].append(failure)
    metrics['recent_failure_count_in_window'] = len(metrics['recent_failures_in_window'])
    metrics['active_runs_by_step'] = dict(sorted(metrics['active_runs_by_step'].items()))
    metrics['oldest_queued_run'] = None
    if queued_runs:
        metrics['oldest_queued_run'] = max(
            queued_runs,
            key=lambda item: item.get('age_seconds') if item.get('age_seconds') is not None else -1,
        )
    metrics['step_duration_summaries'] = sorted(
        [
            {
                'step': step_name,
                'run_count': values['run_count'],
                'average_seconds': round(values['total_seconds'] / values['run_count'], 2),
                'latest_seconds': values['latest_seconds'],
                'latest_finished_at': values['latest_finished_at'],
            }
            for step_name, values in duration_totals.items()
            if values['run_count'] > 0
        ],
        key=lambda item: item['step'],
    )
    metrics['alerts'] = _build_admin_operational_alerts(metrics)
    _emit_admin_operational_alerts(metrics['alerts'])
    return metrics


def _build_project_failure_timeline(user, project_name, workflow_state):
    timeline = []
    summary = workflow_state.get('workflow_summary') or {}
    for failure in (summary.get('recent_failures') or []):
        timeline.append({
            'step': failure.get('step') or 'unknown',
            'job_id': failure.get('job_id'),
            'finished_at': failure.get('finished_at'),
            'error_category': failure.get('error_category') or 'unknown',
            'source': 'archived',
            'detail_url': _build_admin_project_detail_url(user.get('id'), project_name),
        })

    for run in (workflow_state.get('run_history') or []):
        if ProjectService._normalize_workflow_status(run.get('status')) != 'failed':
            continue
        timeline.append({
            'step': run.get('step') or 'unknown',
            'job_id': run.get('job_id') or run.get('run_id'),
            'finished_at': run.get('finished_at') or run.get('started_at') or run.get('queued_at'),
            'error_category': run.get('error_category') or 'unknown',
            'source': 'retained',
            'detail_url': _build_admin_project_detail_url(user.get('id'), project_name),
        })

    deduped_timeline = {}
    for item in timeline:
        key = (item.get('step'), item.get('job_id'), item.get('finished_at'))
        deduped_timeline[key] = item
    return sorted(
        deduped_timeline.values(),
        key=lambda item: item.get('finished_at') or '',
        reverse=True,
    )[:8]


def _build_queue_state_summary(project, workflow_state, inspection, latest_run):
    active_run = inspection.get('active_run') or {}
    step_name = inspection.get('step_name') or latest_run.get('step') or workflow_state.get('current_step')
    queue_state = inspection.get('queue_state') or 'idle'
    job_status = inspection.get('job_status') or inspection.get('active_status')
    latest_status = ProjectService._normalize_workflow_status(latest_run.get('status'))

    summary = {
        'queue_state': queue_state,
        'label': 'Idle',
        'variant': 'secondary',
        'step_name': step_name,
        'job_id': inspection.get('job_id') or latest_run.get('job_id') or latest_run.get('run_id'),
        'job_status': job_status,
        'summary': 'No live queue state is currently blocking this project.',
        'recommendation': 'Requeue the latest step if processing should continue.',
        'can_cancel': False,
        'can_requeue': bool(step_name and project.get('video_count')),
        'can_clear_stale': False,
    }

    if queue_state == 'healthy_queued':
        summary.update({
            'label': 'Healthy queued',
            'variant': 'info',
            'summary': 'A live queue record exists and the worker has not started this step yet.',
            'recommendation': 'Wait for the worker to start it, or cancel if this project should stop before execution.',
            'can_cancel': True,
            'can_requeue': False,
        })
    elif queue_state == 'healthy_running':
        summary.update({
            'label': 'Healthy running',
            'variant': 'info',
            'summary': 'A live worker is actively processing this step.',
            'recommendation': 'Let it finish unless the worker is stuck or the project needs to be stopped immediately.',
            'can_cancel': True,
            'can_requeue': False,
        })
    elif queue_state == 'blocked_missing_queue_record':
        summary.update({
            'label': 'Blocked by stale workflow state',
            'variant': 'danger',
            'summary': 'The project still shows an active run, but the queue record is missing.',
            'recommendation': 'Clear the stale run first. After the project is clear, requeue the step if work should resume.',
            'can_requeue': False,
            'can_clear_stale': True,
        })
    elif queue_state == 'queue_state_unknown':
        summary.update({
            'label': 'Queue state unavailable',
            'variant': 'warning',
            'summary': 'The project looks active, but Redis could not be queried to confirm the live queue state.',
            'recommendation': 'Check Redis and the worker before cancelling or clearing workflow state.',
            'can_requeue': False,
        })
    elif queue_state == 'stale_active_run':
        summary.update({
            'label': 'Stale active run',
            'variant': 'warning',
            'summary': 'Workflow state still marks this project active even though the queue status is no longer live.',
            'recommendation': 'Inspect the queue status shown below and clear stale state if the job is truly gone.',
            'can_requeue': False,
            'can_clear_stale': True,
        })
    elif latest_status == 'failed':
        summary.update({
            'label': 'Ready to retry',
            'variant': 'warning',
            'summary': 'No live queue job is blocking this project, and the latest run failed.',
            'recommendation': 'Review the failure timeline, then requeue the step when the project is ready.',
        })
    elif latest_status == 'completed':
        summary.update({
            'label': 'Completed',
            'variant': 'success',
            'summary': 'No live queue job is blocking this project and the latest run completed.',
            'recommendation': 'Only requeue if you need to rerun the same step after changing inputs or clearing outputs.',
        })

    return summary


def _cancel_project_workflow_run(username, name):
    from app.queue import get_redis_connection

    state = ProjectService.load_workflow_state(username, name)
    active_run = state.get('active_run') or {}
    step_name = active_run.get('step')
    job_id = active_run.get('job_id')

    if not step_name or not job_id:
        ProjectService.log_operational_event(
            'workflow_cancel_missing_active_run',
            user_storage_key=username,
            project=name,
        )
        return {'success': False, 'error': 'No queued or running workflow step found for this project.'}, 409

    connection = None
    try:
        connection = get_redis_connection()
        try:
            job = Job.fetch(job_id, connection=connection)
        except NoSuchJobError:
            state = ProjectService.cancel_workflow_run(
                username,
                name,
                step_name,
                reason='Cancelled after the queue record disappeared.',
                job_id=job_id,
            )
            ProjectService.append_log(username, name, f'Workflow step {step_name} cancelled after queue record disappeared.')
            ProjectService.log_operational_event(
                'workflow_cancelled_missing_queue_record',
                user_storage_key=username,
                project=name,
                step=step_name,
                job_id=job_id,
            )
            return {
                'success': True,
                'job_id': job_id,
                'step': step_name,
                'state': ProjectService.serialize_workflow_state_for_user(state),
            }, 200

        job_status = normalize_rq_job_status(job.get_status())

        if job_status in ('queued', 'deferred', 'scheduled'):
            try:
                job.cancel()
                reason = 'Cancelled before the worker started.'
            except InvalidJobOperation:
                refreshed_status = normalize_rq_job_status(job.get_status(refresh=True))
                if refreshed_status in ('started', 'running'):
                    try:
                        send_stop_job_command(connection, job_id)
                    except Exception as exc:
                        current_app.logger.exception('Unable to stop running workflow job %s', job_id)
                        return {'success': False, 'error': 'Unable to stop the running workflow job.'}, 409
                    reason = 'Stop requested for the running worker job.'
                else:
                    reason = 'Cancelled before the worker started.'
        elif job_status in ('started', 'running'):
            try:
                send_stop_job_command(connection, job_id)
            except Exception as exc:
                current_app.logger.exception('Unable to stop running workflow job %s', job_id)
                ProjectService.log_operational_event(
                    'workflow_cancel_stop_failed',
                    level='warning',
                    user_storage_key=username,
                    project=name,
                    step=step_name,
                    job_id=job_id,
                )
                monitoring.capture_exception_with_context(
                    exc,
                    tags={
                        'project': name,
                        'step': step_name,
                        'job_id': job_id,
                        'user_storage_key': username,
                    },
                    contexts={'workflow': {'project': name, 'step': step_name, 'job_id': job_id, 'phase': 'cancel_stop'}},
                )
                return {'success': False, 'error': 'Unable to stop the running workflow job.'}, 409
            reason = 'Stop requested for the running worker job.'
        else:
            return {'success': False, 'error': f'Workflow job is already {job_status or "finished"}.'}, 409
    except RedisError:
        current_app.logger.exception('Redis unavailable while cancelling workflow job %s', job_id)
        return {'success': False, 'error': 'Workflow queue is temporarily unavailable.'}, 503
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass

    state = ProjectService.cancel_workflow_run(
        username,
        name,
        step_name,
        reason=reason,
        job_id=job_id,
    )
    ProjectService.append_log(username, name, f'Workflow step {step_name} cancelled. {reason}')
    return {
        'success': True,
        'job_id': job_id,
        'step': step_name,
        'state': ProjectService.serialize_workflow_state_for_user(state),
    }, 200


def _enqueue_workflow_step_for_project(username, name, step_name):
    from app.jobs import run_workflow_step_job
    from app.queue import get_queue

    project = ProjectService.get_project(username, name)
    if not project:
        return {'success': False, 'error': 'Project not found'}, 404

    if project.get('video_count', 0) <= 0:
        ProjectService.log_operational_event(
            'workflow_enqueue_blocked_no_videos',
            user_storage_key=username,
            project=name,
            step=step_name,
        )
        return {'success': False, 'error': 'Upload videos before starting workflow processing.'}, 400

    workflow_state = ProjectService.load_workflow_state(username, name)
    if workflow_state.get('pending_interventions'):
        ProjectService.log_operational_event(
            'workflow_enqueue_blocked_pending_interventions',
            user_storage_key=username,
            project=name,
            step=step_name,
        )
        return {
            'success': False,
            'error': 'Resolve pending interventions before starting another workflow step.',
            'state': ProjectService.serialize_workflow_state_for_user(workflow_state),
        }, 409

    queue = get_queue()
    run_id = f'{name}-{step_name}-{datetime.now().strftime("%Y%m%d%H%M%S%f")}-{secrets.token_hex(4)}'
    queue_name = current_app.config['RQ_QUEUE_NAME']
    start_result = ProjectService.enqueue_workflow_run(
        username,
        name,
        step_name,
        job_id=run_id,
        queue_name=queue_name,
    )

    if not start_result.get('started'):
        return {
            'success': False,
            'error': 'A workflow step is already queued or running for this project.',
            'active_run': start_result.get('active_run'),
            'state': ProjectService.serialize_workflow_state_for_user(start_result.get('state') or {}),
        }, 409

    try:
        job = queue.enqueue(
            run_workflow_step_job,
            username,
            name,
            step_name,
            run_id,
            job_id=run_id,
            job_timeout=current_app.config['RQ_JOB_TIMEOUT'],
            result_ttl=current_app.config['RQ_RESULT_TTL'],
            failure_ttl=current_app.config['RQ_FAILURE_TTL'],
            description=f'{name}:{step_name}',
            meta={'project': name, 'step': step_name, 'username': username},
        )
    except Exception as exc:
        error_message = f'ERROR: Failed to enqueue {step_name}: {exc}'
        classification = classify_workflow_error(error_message)
        ProjectService.finish_workflow_run(
            username,
            name,
            step_name,
            'failed',
            errors=[error_message],
            error_details=[{
                'message': error_message,
                'category': classification['category'],
                'next_action': classification['next_action'],
            }],
            job_id=run_id,
        )
        current_app.logger.exception('Failed to enqueue workflow step %s for project %s', step_name, name)
        ProjectService.log_operational_event(
            'workflow_enqueue_failed',
            level='warning',
            user_storage_key=username,
            project=name,
            step=step_name,
            job_id=run_id,
            error_category=classification['category'],
        )
        monitoring.capture_exception_with_context(
            exc,
            tags={
                'project': name,
                'step': step_name,
                'job_id': run_id,
                'user_storage_key': username,
            },
            contexts={'workflow': {'project': name, 'step': step_name, 'job_id': run_id, 'phase': 'enqueue'}},
            extras={'error_category': classification['category']},
        )
        return {'success': False, 'error': 'Unable to queue workflow step.'}, 500

    state = ProjectService.load_workflow_state(username, name)
    ProjectService.log_operational_event(
        'workflow_enqueue_request_succeeded',
        user_storage_key=username,
        project=name,
        step=step_name,
        job_id=job.id,
    )
    return {
        'success': True,
        'job_id': job.id,
        'step': step_name,
        'active_run': state.get('active_run'),
        'state': ProjectService.serialize_workflow_state_for_user(state),
    }, 200


@bp.route('/admin/users/<int:user_id>/delete', methods=['POST'])
@admin_required
def admin_delete_user(user_id):
    user = AuthService.get_user_by_id(user_id)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('main.admin_dashboard'))

    if user_id == session.get('user_id'):
        flash('You cannot delete your own admin account.', 'warning')
        return redirect(url_for('main.admin_dashboard'))

    if _user_has_active_runs(user['storage_key']):
        ProjectService.log_operational_event(
            'admin_delete_user_blocked_active_run',
            admin_email=session.get('email'),
            user_storage_key=user['storage_key'],
            target_user_id=user_id,
        )
        flash('Stop the user\'s active workflow jobs before deleting the account.', 'warning')
        return redirect(url_for('main.admin_dashboard'))

    AuthService.delete_user(user_id)
    flash(f'Deleted user account for {user["email"]}.', 'success')
    return redirect(url_for('main.admin_dashboard'))


@bp.route('/admin/users/<int:user_id>/delete-data', methods=['POST'])
@admin_required
def admin_delete_user_data(user_id):
    user = AuthService.get_user_by_id(user_id)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('main.admin_dashboard'))

    if _user_has_active_runs(user['storage_key']):
        ProjectService.log_operational_event(
            'admin_delete_user_data_blocked_active_run',
            admin_email=session.get('email'),
            user_storage_key=user['storage_key'],
            target_user_id=user_id,
        )
        flash('Stop the user\'s active workflow jobs before deleting stored project data.', 'warning')
        return redirect(url_for('main.admin_dashboard'))

    AuthService.delete_user_data(user_id)
    flash(f'Deleted stored project data for {user["email"]}.', 'success')
    return redirect(url_for('main.admin_dashboard'))


@bp.route('/admin/users/<int:user_id>/projects/<name>')
@admin_required
def admin_project_detail(user_id, name):
    user = AuthService.get_user_by_id(user_id)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('main.admin_dashboard'))

    project = ProjectService.get_project_state_summary(user['storage_key'], name)
    if not project:
        flash('Project not found.', 'danger')
        return redirect(url_for('main.admin_dashboard'))

    workflow_state = ProjectService.load_workflow_state(user['storage_key'], name)
    recent_log_view = _build_log_view(
        user['storage_key'],
        name,
        max_lines=current_app.config.get('ADMIN_PROJECT_LOG_VIEW_MAX_LINES', 200),
    )
    artifact_summary = ProjectService.get_project_artifact_summary(user['storage_key'], name)
    active_run = workflow_state.get('active_run') or {}
    latest_run = (workflow_state.get('run_history') or [None])[-1] or {}
    failure_timeline = _build_project_failure_timeline(user, name, workflow_state)
    queue_inspection = ProjectService.inspect_active_run_queue_state(user['storage_key'], name, state=workflow_state)
    queue_state_summary = _build_queue_state_summary(project, workflow_state, queue_inspection, latest_run)

    return render_template(
        'admin/project_detail.html',
        admin_mode=True,
        managed_user=user,
        project=project,
        artifact_summary=artifact_summary,
        recent_logs=recent_log_view['lines'],
        recent_log_view=recent_log_view,
        active_run=active_run,
        latest_run=latest_run,
        failure_timeline=failure_timeline,
        queue_inspection=queue_inspection,
        queue_state_summary=queue_state_summary,
        workflow_state=workflow_state,
        workflow_state_pretty=json.dumps(workflow_state, indent=2),
        patient_selection_pretty=json.dumps(project.get('patient_selection') or {}, indent=2),
        results_validation_pretty=json.dumps(project.get('results_validation') or {}, indent=2),
    )


@bp.route('/admin/users/<int:user_id>/projects/<name>/workflow/cancel', methods=['POST'])
@admin_required
def admin_project_cancel_workflow(user_id, name):
    user = AuthService.get_user_by_id(user_id)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('main.admin_dashboard'))

    result, status_code = _cancel_project_workflow_run(user['storage_key'], name)
    if result.get('success'):
        ProjectService.record_admin_workflow_action(
            user['storage_key'],
            name,
            action='admin_cancel_job',
            admin_email=session.get('email'),
            step_name=result.get('step'),
            job_id=result.get('job_id'),
            note='Admin cancelled the active workflow job from the project detail page.',
        )
        flash(f'Cancelled workflow step {result.get("step")}.', 'success')
    else:
        flash(result.get('error') or 'Unable to cancel workflow job.', 'warning' if status_code == 409 else 'danger')

    return redirect(url_for('main.admin_project_detail', user_id=user_id, name=name))


@bp.route('/admin/users/<int:user_id>/projects/<name>/workflow/clear-stale', methods=['POST'])
@admin_required
def admin_project_clear_stale_workflow(user_id, name):
    user = AuthService.get_user_by_id(user_id)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('main.admin_dashboard'))

    project = ProjectService.get_project(user['storage_key'], name)
    if not project:
        flash('Project not found.', 'danger')
        return redirect(url_for('main.admin_dashboard'))

    inspection = ProjectService.inspect_active_run_queue_state(user['storage_key'], name)
    active_run = inspection.get('active_run') or {}
    step_name = inspection.get('step_name')
    job_id = inspection.get('job_id')
    job_status = inspection.get('job_status')

    if not step_name or not job_id:
        flash('No stale workflow state to clear for this project.', 'warning')
        return redirect(url_for('main.admin_project_detail', user_id=user_id, name=name))

    if inspection.get('is_live'):
        flash('A live queued or running workflow job still exists. Cancel it before clearing state.', 'warning')
        return redirect(url_for('main.admin_project_detail', user_id=user_id, name=name))

    reason = 'Cleared stale workflow state after the queue job was no longer live.'
    state = ProjectService.cancel_workflow_run(
        user['storage_key'],
        name,
        step_name,
        reason=reason,
        job_id=job_id,
    )
    ProjectService.append_log(
        user['storage_key'],
        name,
        f'Admin cleared stale workflow state for step {step_name}. Queue status: {job_status or "unknown"}.',
    )
    ProjectService.record_admin_workflow_action(
        user['storage_key'],
        name,
        action='admin_clear_stale_run',
        admin_email=session.get('email'),
        step_name=step_name,
        job_id=job_id,
        note=f'Admin cleared stale workflow state. Queue status: {job_status or "unknown"}.',
    )
    flash(f'Cleared stale workflow state for step {step_name}.', 'success')
    return redirect(url_for('main.admin_project_detail', user_id=user_id, name=name))


@bp.route('/admin/users/<int:user_id>/projects/<name>/workflow/requeue', methods=['POST'])
@admin_required
def admin_project_requeue_workflow(user_id, name):
    user = AuthService.get_user_by_id(user_id)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('main.admin_dashboard'))

    project = ProjectService.get_project(user['storage_key'], name)
    if not project:
        flash('Project not found.', 'danger')
        return redirect(url_for('main.admin_dashboard'))

    workflow_state = ProjectService.load_workflow_state(user['storage_key'], name)
    inspection = ProjectService.inspect_active_run_queue_state(user['storage_key'], name, state=workflow_state)
    if inspection.get('is_live'):
        flash('A workflow job is still queued or running for this project. Cancel it before requeueing.', 'warning')
        return redirect(url_for('main.admin_project_detail', user_id=user_id, name=name))

    active_run = inspection.get('active_run') or {}
    latest_run = (workflow_state.get('run_history') or [None])[-1] or {}
    step_name = active_run.get('step') or latest_run.get('step') or workflow_state.get('current_step')

    if step_name not in WORKFLOW_STEP_KEYS:
        flash('No workflow step is available to requeue for this project.', 'warning')
        return redirect(url_for('main.admin_project_detail', user_id=user_id, name=name))

    if active_run.get('job_id') and inspection.get('job_status') in {'missing', 'unknown'}:
        flash('Clear the stale workflow state before requeueing this step.', 'warning')
        return redirect(url_for('main.admin_project_detail', user_id=user_id, name=name))

    result, status_code = _enqueue_workflow_step_for_project(user['storage_key'], name, step_name)
    if result.get('success'):
        ProjectService.append_log(user['storage_key'], name, f'Admin requeued workflow step {step_name}.')
        ProjectService.record_admin_workflow_action(
            user['storage_key'],
            name,
            action='admin_requeue_step',
            admin_email=session.get('email'),
            step_name=step_name,
            job_id=result.get('job_id'),
            note='Admin requeued the workflow step from the project detail page.',
        )
        flash(f'Requeued workflow step {step_name}.', 'success')
    else:
        flash(result.get('error') or 'Unable to requeue workflow step.', 'warning' if status_code == 409 else 'danger')

    return redirect(url_for('main.admin_project_detail', user_id=user_id, name=name))

@bp.route('/create_project', methods=['POST'])
@login_required
def create_project():
    name = request.form.get('name')
    description = request.form.get('description')
    
    if not name:
        flash('Project name is required', 'danger')
        return redirect(url_for('main.index'))
        
    try:
        created = ProjectService.create_project(session['username'], name, description)
        created_name = created['name']
        flash(f'Project {created_name} created successfully', 'success')
        return redirect(url_for('main.project_manage', name=created_name))
    except ValueError as e:
        flash(str(e), 'danger')
        
    return redirect(url_for('main.index'))

@bp.route('/project/<name>/update', methods=['POST'])
@login_required
def update_project(name):
    new_name = request.form.get('name')
    description = request.form.get('description')

    if not new_name or not new_name.strip():
        flash('Project name is required', 'danger')
        return redirect(url_for('main.index'))

    try:
        updated_project = ProjectService.update_project_metadata(
            session['username'],
            current_name=name,
            new_name=new_name,
            description=description
        )
        if updated_project.get('name') != name:
            flash(f'Project renamed to "{updated_project.get("name")}"', 'success')
        else:
            flash(f'Project "{name}" updated successfully', 'success')
    except ValueError as e:
        flash(str(e), 'danger')
    except Exception as e:
        flash(f'Unable to update project: {str(e)}', 'danger')

    return redirect(url_for('main.index'))

@bp.route('/project/<name>/delete', methods=['POST'])
@login_required
def delete_project(name):
    try:
        ProjectService.delete_project(session['username'], name)
        flash(f'Project "{name}" has been deleted.', 'success')
    except ValueError as e:
        flash(str(e), 'danger')
    except Exception as e:
        flash(f'Error deleting project: {str(e)}', 'danger')
        
    return redirect(url_for('main.index'))

@bp.route('/project/<name>')
@login_required
def project_dashboard(name):
    project_summary = ProjectService.get_project_state_summary(session['username'], name)
    if not project_summary:
        flash('Project not found', 'danger')
        return redirect(url_for('main.index'))

    target_endpoint = ProjectService.get_project_open_target(
        session['username'],
        name,
        project=project_summary
    )
    return redirect(url_for(target_endpoint, name=name))

@bp.route('/project/<name>/workflow')
@login_required
def project_workflow(name):
    project = ProjectService.get_project(session['username'], name)
    if not project:
        flash('Project not found', 'danger')
        return redirect(url_for('main.index'))
    has_videos = project.get('video_count', 0) > 0
    return render_template('steps/workflow.html', project=project, active_step='workflow', has_videos=has_videos)

@bp.context_processor
def inject_project_info():
    """Injects current user info and next step info into templates."""
    context = {
        'current_user': {
            'id': session.get('user_id'),
            'email': session.get('email'),
            'full_name': session.get('full_name'),
            'storage_key': session.get('username'),
            'is_admin': bool(session.get('is_admin')),
        }
    }
    name = request.view_args.get('name') if request.view_args else None
    if name and session.get('username'):
        context['next_step'] = ProjectService.get_next_step_info(session['username'], name)
    return context

# Step routes

@bp.route('/project/<name>/manage')
@login_required
def project_manage(name):
    project = ProjectService.get_project(session['username'], name)
    if not project:
        flash('Project not found', 'danger')
        return redirect(url_for('main.index'))

    videos = get_project_videos(session['username'], name)
    log_view = _build_log_view(
        session['username'],
        name,
        max_lines=current_app.config.get('PROJECT_LOG_VIEW_MAX_LINES', 250),
    )

    # Get tracking quality scores for videos
    video_quality_scores = {}
    project_path = ProjectService.get_project_path(session['username'], name)
    video_dir = os.path.join(project_path, 'processed_videos')

    if os.path.exists(video_dir):
        for video in os.listdir(video_dir):
            if video.lower().endswith(ProjectService.get_allowed_video_extensions(with_dot=True)):
                video_name = os.path.splitext(video)[0]
                report = VisualizationService.get_tracking_quality_report(
                    session['username'],
                    name,
                    video_name
                )
                if report:
                    # Use filename as key to match template expectations
                    video_quality_scores[video] = {
                        'quality_score': report.get('quality_score'),
                        'persons_detected': report.get('persons_detected', 0),
                        'recommended_patient_id': report.get('recommended_patient_id')
                    }

    return render_template('steps/manage_videos.html',
                          project=project,
                          videos=videos,
                          logs=log_view['lines'],
                          log_view=log_view,
                          active_step='manage',
                          video_quality_scores=video_quality_scores,
                          max_request_bytes=current_app.config.get('MAX_CONTENT_LENGTH') or 0,
                          max_request_label=ProjectService.format_bytes(current_app.config.get('MAX_CONTENT_LENGTH') or 0),
                          max_upload_bytes_per_file=current_app.config.get('MAX_UPLOAD_BYTES_PER_FILE') or 0,
                          max_upload_label=ProjectService.format_bytes(current_app.config.get('MAX_UPLOAD_BYTES_PER_FILE') or 0),
                          chunk_upload_bytes=_chunk_upload_size_bytes(),
                          chunk_upload_label=ProjectService.format_bytes(_chunk_upload_size_bytes()))

@bp.route('/project/<name>/rotation')
@login_required
def project_rotation(name):
    project = ProjectService.get_project(session['username'], name)
    if not project:
        return redirect(url_for('main.index'))
    videos = get_project_videos(session['username'], name)
    log_view = _build_log_view(session['username'], name, max_lines=current_app.config.get('PROJECT_LOG_VIEW_MAX_LINES', 250))
    return render_template('steps/rotation.html', project=project, videos=videos, logs=log_view['lines'], log_view=log_view, active_step='rotation')

@bp.route('/project/<name>/keypoints')
@login_required
def project_keypoints(name):
    project = ProjectService.get_project(session['username'], name)
    if not project:
        return redirect(url_for('main.index'))
    videos = get_project_videos(session['username'], name)
    log_view = _build_log_view(session['username'], name, max_lines=current_app.config.get('PROJECT_LOG_VIEW_MAX_LINES', 250))
    return render_template('steps/keypoints.html', project=project, videos=videos, logs=log_view['lines'], log_view=log_view, active_step='keypoints')

@bp.route('/project/<name>/detection')
@login_required
def project_detection(name):
    project = ProjectService.get_project(session['username'], name)
    if not project:
        return redirect(url_for('main.index'))
    videos = get_project_videos(session['username'], name)
    log_view = _build_log_view(session['username'], name, max_lines=current_app.config.get('PROJECT_LOG_VIEW_MAX_LINES', 250))
    return render_template('steps/detection.html', project=project, videos=videos, logs=log_view['lines'], log_view=log_view, active_step='detection')

@bp.route('/project/<name>/smoothing')
@login_required
def project_smoothing(name):
    project = ProjectService.get_project(session['username'], name)
    if not project:
        return redirect(url_for('main.index'))
    videos = get_project_videos(session['username'], name)
    log_view = _build_log_view(session['username'], name, max_lines=current_app.config.get('PROJECT_LOG_VIEW_MAX_LINES', 250))
    return render_template('steps/smoothing.html', project=project, videos=videos, logs=log_view['lines'], log_view=log_view, active_step='smoothing')

@bp.route('/project/<name>/express')
@login_required
def project_express(name):
    # Backward-compatible route alias to automated workflow.
    return redirect(url_for('main.project_workflow', name=name))

@bp.route('/project/<name>/results')
@login_required
def project_results(name):
    project = ProjectService.get_project(session['username'], name)
    if not project:
        return redirect(url_for('main.index'))
    
    log_view = _build_log_view(
        session['username'],
        name,
        max_lines=current_app.config.get('PROJECT_LOG_VIEW_MAX_LINES', 250),
    )
    
    # Load results
    results = []
    results_validation = ProjectService.validate_results_file(session['username'], name)

    if results_validation.get('valid'):
        results_path = results_validation['path']
        import pandas as pd
        try:
            df = pd.read_csv(results_path)
            results = normalize_result_records(df.to_dict('records'))
        except Exception:
            pass
    elif results_validation.get('reason') and os.path.exists(results_validation['path']):
        flash(results_validation['reason'], 'warning')
            
    return render_template('steps/results.html', project=project, results=results, logs=log_view['lines'], log_view=log_view, active_step='results')

@bp.route('/project/<name>/download_results')
@login_required
def download_results(name):
    results_validation = ProjectService.validate_results_file(session['username'], name)

    if results_validation.get('valid'):
        return send_file(
            results_validation['path'],
            as_attachment=True,
            download_name=f'{name}_dystonia_results.csv'
        )

    flash(results_validation.get('reason') or 'No results available to download.', 'warning')
    return redirect(url_for('main.project_results', name=name))


@bp.route('/project/<name>/download_results_pdf')
@login_required
def download_results_pdf(name):
    if not ProjectService.get_project(session['username'], name):
        flash('Project not found', 'danger')
        return redirect(url_for('main.index'))

    results_validation = ProjectService.validate_results_file(session['username'], name)
    if not results_validation.get('valid'):
        flash(results_validation.get('reason') or 'No results available to export as PDF.', 'warning')
        return redirect(url_for('main.project_results', name=name))

    import pandas as pd
    from app.services.dystonia_service import DystoniaService

    df = pd.read_csv(results_validation['path'])
    results = normalize_result_records(df.to_dict('records'))
    pdf_bytes = DystoniaService.build_results_pdf(name, results)
    return send_file(
        io.BytesIO(pdf_bytes),
        mimetype='application/pdf',
        as_attachment=True,
        download_name=f'{name}_dystonia_results.pdf',
    )


@bp.route('/project/<name>/download_kinematics')
@login_required
def download_kinematics(name):
    if not ProjectService.get_project(session['username'], name):
        flash('Project not found', 'danger')
        return redirect(url_for('main.index'))

    from app.services.dystonia_service import DystoniaService

    csv_text = DystoniaService.export_project_kinematics_csv(session['username'], name)
    if not csv_text:
        flash('No tracking kinematics available to export. Run keypoint extraction and tracking first.', 'warning')
        return redirect(url_for('main.project_results', name=name))

    return send_file(
        io.BytesIO(csv_text.encode('utf-8')),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'{name}_kinematics.csv',
    )

# Action routes

@bp.route('/project/<name>/uploads/init', methods=['POST'])
@login_required
def init_chunked_upload(name):
    payload = request.get_json(silent=True) or request.form
    try:
        manifest = ProjectService.init_chunked_upload(
            session['username'],
            name,
            filename=payload.get('filename'),
            file_size=payload.get('fileSize'),
            chunk_size=payload.get('chunkSize') or _chunk_upload_size_bytes(),
            total_chunks=payload.get('totalChunks'),
        )
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400

    return jsonify({
        'success': True,
        'upload': _serialize_upload_manifest(manifest),
        'chunkUploadBytes': _chunk_upload_size_bytes(),
    })


@bp.route('/project/<name>/uploads/<upload_id>/status', methods=['GET'])
@login_required
def chunked_upload_status(name, upload_id):
    manifest = ProjectService.load_upload_manifest(session['username'], name, upload_id)
    if manifest is None:
        return jsonify({'success': False, 'error': 'Upload session not found.'}), 404
    return jsonify({'success': True, 'upload': _serialize_upload_manifest(manifest)})


@bp.route('/project/<name>/uploads/<upload_id>/chunk', methods=['POST'])
@login_required
def upload_chunk(name, upload_id):
    chunk = request.files.get('chunk')
    try:
        manifest = ProjectService.store_upload_chunk(
            session['username'],
            name,
            upload_id,
            request.form.get('chunkIndex'),
            chunk,
        )
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400

    return jsonify({'success': True, 'upload': _serialize_upload_manifest(manifest)})


@bp.route('/project/<name>/uploads/<upload_id>/finalize', methods=['POST'])
@login_required
def finalize_chunked_upload(name, upload_id):
    try:
        manifest = ProjectService.finalize_chunked_upload(session['username'], name, upload_id)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400

    return jsonify({
        'success': True,
        'message': f'"{manifest.get("filename")}" uploaded successfully.',
        'upload': _serialize_upload_manifest(manifest),
        'redirectUrl': url_for('main.project_manage', name=name),
    })


@bp.route('/project/<name>/uploads/<upload_id>', methods=['DELETE'])
@login_required
def cancel_chunked_upload(name, upload_id):
    cancelled = ProjectService.cancel_chunked_upload(session['username'], name, upload_id)
    return jsonify({'success': cancelled})

@bp.route('/project/<name>/upload', methods=['POST'])
@login_required
def upload_video(name):
    if not ProjectService.get_project(session['username'], name):
        flash('Project not found', 'danger')
        return redirect(url_for('main.index'))
    if ProjectService.project_has_active_run(session['username'], name):
        flash('Stop the active workflow job before uploading videos.', 'danger')
        return redirect(url_for('main.project_manage', name=name))
    if 'videos' not in request.files:
        flash('No file part', 'danger')
        return redirect(url_for('main.project_manage', name=name))

    files = request.files.getlist('videos')
    max_file_size = current_app.config.get('MAX_UPLOAD_BYTES_PER_FILE') or 0
    valid_files = []
    invalid_type_files = []

    for file in files:
        if file.filename == '':
            continue
        if not VideoService.allowed_file(file.filename):
            invalid_type_files.append(file.filename)
            continue

        file_size = VideoService.get_upload_size(file)
        if max_file_size and file_size > max_file_size:
            flash(
                f'"{file.filename}" is larger than the per-file upload limit of '
                f'{ProjectService.format_bytes(max_file_size)}. '
                'Choose a smaller file or split it into a shorter video before uploading.',
                'danger'
            )
            return redirect(url_for('main.project_manage', name=name))

        valid_files.append((file, file_size))

    total_upload_bytes = sum(file_size for _, file_size in valid_files)

    try:
        ProjectService.ensure_storage_available(session['username'], total_upload_bytes)
    except ValueError as e:
        flash(str(e), 'danger')
        return redirect(url_for('main.project_manage', name=name))

    count = 0
    for file, _ in valid_files:
        if VideoService.get_add_video(session['username'], name, file):
            count += 1

    if invalid_type_files:
        flash(
            'Skipped unsupported files: ' + ', '.join(invalid_type_files),
            'warning'
        )

    if count > 0:
        flash(f'{count} videos uploaded successfully', 'success')
        # Update project video count
        project = ProjectService.get_project(session['username'], name)
        if project:
            project['video_count'] = len([f for f in os.listdir(os.path.join(ProjectService.get_project_path(session['username'], name), 'videos')) if VideoService.allowed_file(f)])
            ProjectService.save_project_config(session['username'], name, project)
        ProjectService.mark_videos_uploaded(session['username'], name)
    else:
        flash('No valid videos uploaded', 'warning')
        
    return redirect(url_for('main.project_manage', name=name))

@bp.route('/project/<name>/delete_video/<filename>', methods=['POST'])
@login_required
def delete_video(name, filename):
    if not ProjectService.get_project(session['username'], name):
        flash('Project not found', 'danger')
        return redirect(url_for('main.index'))
    if ProjectService.project_has_active_run(session['username'], name):
        flash('Stop the active workflow job before deleting videos.', 'danger')
        return redirect(url_for('main.project_manage', name=name))
    success, message = VideoService.delete_video_all(session['username'], name, filename)
    
    if success:
        state_changed = ProjectService.handle_deleted_video(session['username'], name, filename)
        flash(f'Video {filename} and associated data deleted', 'success')
        ProjectService.append_log(session['username'], name, f"Deleted video and data: {filename}")
        if state_changed:
            ProjectService.append_log(session['username'], name, f"Removed patient selection or results entries for deleted video: {filename}")
        
        # Update video count
        project = ProjectService.get_project(session['username'], name)
        if project:
            project['video_count'] = len(get_project_videos(session['username'], name))
            project['last_update'] = datetime.now().isoformat()
            ProjectService.save_project_config(session['username'], name, project)
    else:
        flash(f'Error deleting video: {message}', 'danger')
        ProjectService.append_log(session['username'], name, f"Error deleting video {filename}: {message}")
        
    return redirect(url_for('main.project_manage', name=name))

# Legacy processing routes

def legacy_process_response(name, step_name):
    workflow_url = url_for('main.project_workflow', name=name)
    message = (
        f'The direct {step_name} processing endpoint has been retired. '
        'Use the Automated Analysis workflow to queue background processing.'
    )
    structured = request.args.get('structured') == '1'
    prefers_json = structured or request.accept_mimetypes.best == 'application/json'

    if prefers_json:
        return {
            'success': False,
            'error': message,
            'workflow_url': workflow_url,
        }, 410

    flash(message, 'info')
    return redirect(workflow_url)

@bp.route('/project/<name>/process/correction')
@login_required
def process_correction(name):
    return legacy_process_response(name, 'rotation')

@bp.route('/project/<name>/process/keypoints')
@login_required
def process_keypoints(name):
    return legacy_process_response(name, 'keypoints')

@bp.route('/project/<name>/process/tracking')
@login_required
def process_tracking(name):
    return legacy_process_response(name, 'tracking')

@bp.route('/project/<name>/process/smoothing')
@login_required
def process_smoothing(name):
    return legacy_process_response(name, 'smoothing')

@bp.route('/project/<name>/process/dystonia')
@login_required
def process_dystonia(name):
    return legacy_process_response(name, 'dystonia')


def normalize_result_records(records):
    normalized_rows = []

    def get_value(record, *keys):
        for key in keys:
            if key in record and record[key] not in (None, ''):
                return record[key]
        return None

    for record in records:
        prediction = get_value(record, 'prediction', 'Prediction')
        status = get_value(record, 'status', 'Status')
        detected = get_value(record, 'Dystonia Detected', 'dystonia_detected')

        if detected is None:
            if prediction is not None:
                detected = 'Yes' if int(prediction) == 1 else 'No'
            elif status is not None:
                detected = 'Yes' if str(status).strip().lower() == 'present' else 'No'
            else:
                detected = 'Unknown'

        raw_severity = get_value(record, 'GDRS Severity Score', 'gdrs_severity_score', 'severity_score', 'severity')
        if raw_severity is not None and isinstance(raw_severity, float) and math.isnan(raw_severity):
            raw_severity = None

        if raw_severity is None:
            severity_display = '0.0' if detected == 'No' else 'N/A'
        else:
            raw_severity_str = str(raw_severity).strip()
            raw_severity_lower = raw_severity_str.lower()
            if raw_severity_lower == 'unavailable':
                severity_display = 'Unavailable'
            elif raw_severity_lower in ('n/a', 'nan', ''):
                severity_display = '0.0' if detected == 'No' else 'N/A'
            else:
                try:
                    sev_val = float(raw_severity_str)
                    if math.isnan(sev_val):
                        severity_display = '0.0' if detected == 'No' else 'N/A'
                    elif sev_val == 0.0:
                        severity_display = '0.0'
                    else:
                        severity_display = f'{sev_val:.2f}'
                except ValueError:
                    severity_display = raw_severity_str

        normalized_rows.append({
            'project_name': get_value(record, 'Project Name', 'project_name'),
            'video': get_value(record, 'Video Name', 'video_name', 'video') or 'Unknown',
            'patient_id': get_value(record, 'Selected Patient ID', 'patient_id') or 0,
            'selection_source': get_value(record, 'Patient Selection Source', 'patient_selection_source'),
            'detected': detected,
            'severity_score': severity_display,
            'summary': get_value(record, 'Result Summary', 'result_summary') or status or 'No summary available.',
            'analyzed_at': get_value(record, 'Analysis Timestamp', 'analysis_timestamp')
        })

    return normalized_rows

def build_step_interventions(username, project_name, step_name):
    interventions = []
    state = ProjectService.load_workflow_state(username, project_name)
    step_errors = state.get('step_errors', {}).get(step_name, [])

    if step_name == 'tracking':
        project_dir = ProjectService.get_project_path(username, project_name)
        video_dir = os.path.join(project_dir, 'processed_videos')
        videos = []
        if os.path.exists(video_dir):
            videos = [f for f in os.listdir(video_dir) if f.lower().endswith(ProjectService.get_allowed_video_extensions(with_dot=True))]

        for video in videos:
            video_name = os.path.splitext(video)[0]
            report = VisualizationService.get_tracking_quality_report(username, project_name, video_name)
            if not report:
                continue

            persons = report.get('persons_detected', [])
            persons_count = len(persons)
            top_person = persons[0] if persons else None
            confidence = float(top_person.get('average_confidence', 0.0)) if top_person else 0.0

            if confidence < 0.7 or persons_count > 3:
                reason_parts = []
                if confidence < 0.7:
                    reason_parts.append('low confidence (<70%)')
                if persons_count > 3:
                    reason_parts.append('more than 3 people detected')

                interventions.append({
                    'id': f'tracking-{video_name}',
                    'step': 'tracking',
                    'video_name': video,
                    'type': 'patient_selection',
                    'reason': ' and '.join(reason_parts),
                    'details': {
                        'confidence': confidence,
                        'people_detected': persons_count,
                        'candidates': [
                            {
                                'person_id': p.get('person_id'),
                                'average_confidence': p.get('average_confidence'),
                                'quality_score': p.get('quality_score'),
                                'status': p.get('status')
                            }
                            for p in persons[:8]
                        ]
                    },
                    'actions': ['select_patient', 'retry', 'skip', 'continue']
                })

    if step_name in ('rotation', 'smoothing'):
        for idx, error in enumerate(step_errors):
            match = re.search(r'([\w\-.]+\.(?:mp4|mov|avi|m4v))', error, re.IGNORECASE)
            video_name = match.group(1) if match else None
            details = (state.get('step_error_details', {}).get(step_name) or [])
            detail = details[idx] if idx < len(details) else None
            interventions.append({
                'id': f'{step_name}-error-{idx}',
                'step': step_name,
                'video_name': video_name,
                'type': 'step_failure',
                'reason': error,
                'details': {
                    'raw_error': error,
                    'category': detail.get('category') if detail else None,
                    'next_action': detail.get('next_action') if detail else None
                },
                'actions': ['retry', 'skip', 'continue']
            })

    return interventions


@bp.route('/project/<name>/workflow/interventions')
@login_required
def workflow_interventions(name):
    if not ProjectService.get_project(session['username'], name):
        return jsonify({'error': 'Project not found'}), 404
    step = request.args.get('step')
    if not step:
        return {'interventions': []}
    if step not in WORKFLOW_STEP_KEYS:
        return jsonify({'error': 'Invalid workflow step.'}), 400

    interventions = build_step_interventions(session['username'], name, step)
    ProjectService.set_pending_interventions(session['username'], name, interventions)
    return {'interventions': interventions}


@bp.route('/project/<name>/workflow/start', methods=['POST'])
@login_required
def workflow_start(name):
    payload = request.get_json(silent=True) or {}
    requested_step = payload.get('step')
    workflow_state = ProjectService.load_workflow_state(session['username'], name)
    step_name = requested_step or get_default_workflow_step(workflow_state)

    if step_name not in WORKFLOW_STEP_KEYS:
        return {'success': False, 'error': 'Invalid workflow step.'}, 400
    result, status_code = _enqueue_workflow_step_for_project(session['username'], name, step_name)
    return result, status_code


@bp.route('/project/<name>/workflow/cancel', methods=['POST'])
@login_required
def workflow_cancel(name):
    result, status_code = _cancel_project_workflow_run(session['username'], name)
    return result, status_code


@bp.route('/project/<name>/intervention/status')
@login_required
def intervention_status(name):
    state = ProjectService.sync_active_run_with_queue(
        session['username'],
        name,
        state=ProjectService.load_workflow_state(session['username'], name),
    )
    return ProjectService.serialize_workflow_state_for_user(state)


@bp.route('/project/<name>/intervention', methods=['POST'])
@login_required
def intervention_response(name):
    if not ProjectService.get_project(session['username'], name):
        return jsonify({'success': False, 'error': 'Project not found'}), 404
    payload = request.get_json(silent=True) or {}
    step = payload.get('step')
    action = payload.get('action')
    video_name = payload.get('video_name')
    person_id = payload.get('person_id')

    if not step or not action:
        return {'success': False, 'error': 'Missing step/action'}, 400
    if step not in WORKFLOW_STEP_KEYS:
        return {'success': False, 'error': 'Invalid workflow step.'}, 400
    if action not in {'select_patient', 'retry', 'skip', 'continue'}:
        return {'success': False, 'error': 'Invalid intervention action.'}, 400
    if action == 'select_patient' and person_id is not None:
        try:
            person_id = int(person_id)
        except (TypeError, ValueError):
            return {'success': False, 'error': 'Invalid person_id.'}, 400

    state = ProjectService.load_workflow_state(session['username'], name)
    pending = state.get('pending_interventions', [])

    resolved = []
    remaining = []
    for item in pending:
        if item.get('step') == step and (not video_name or item.get('video_name') == video_name):
            item['status'] = 'resolved'
            resolved.append(item)
        else:
            remaining.append(item)

    state['pending_interventions'] = remaining
    ProjectService.save_workflow_state(session['username'], name, state)

    if action == 'select_patient' and person_id is not None and video_name:
        ProjectService.set_patient_selection(session['username'], name, person_id, video_name=video_name)

    if action == 'retry':
        ProjectService.set_workflow_step_state(session['username'], name, step, 'retry_requested', [])
    elif not any(item.get('step') == step for item in remaining):
        ProjectService.set_workflow_step_state(session['username'], name, step, 'completed', [])

    ProjectService.append_intervention_history(session['username'], name, {
        'timestamp': datetime.now().isoformat(),
        'step': step,
        'action': action,
        'video_name': video_name,
        'person_id': person_id,
        'resolved_count': len(resolved),
        'attempt_number': state.get('step_attempts', {}).get(step),
        'resolved_interventions': resolved
    })

    return {'success': True, 'remaining_interventions': len(remaining)}

def get_project_videos(username, name):
    project_dir = ProjectService.get_project_path(username, name)
    video_dir = os.path.join(project_dir, 'videos')
    if os.path.exists(video_dir):
        return [f for f in os.listdir(video_dir) if VideoService.allowed_file(f)]
    return []

# Visualization routes

@bp.route('/project/<name>/viz/frame/<video_name>')
@login_required
def viz_video_frame(name, video_name):
    """Serve a frame from video.
    
    Query params:
        frame: Frame number (default: 0)
        source: 'original' = from videos/ with rotation applied
                'processed' (default) = from processed_videos/ (already corrected)
    """
    frame_num = request.args.get('frame', 0, type=int)
    source = request.args.get('source', 'processed')  # Default to processed
    
    try:
        video_name = ProjectService._validate_single_segment(os.path.splitext(video_name)[0], label='Video name')
        project_dir = ProjectService.get_project_path(session['username'], name)
    except ValueError:
        return Response('Invalid project or video name', status=404)
    video_dir = os.path.join(project_dir, 'videos')
    processed_dir = os.path.join(project_dir, 'processed_videos')
    
    video_path = None
    rotation = 0
    
    if source == 'original':
        # Always use original videos with rotation from exiftool
        for ext in ProjectService.get_allowed_video_extensions(with_dot=True):
            test_path = os.path.join(video_dir, video_name + ext)
            if os.path.exists(test_path):
                video_path = test_path
                rotation = VideoService.get_video_rotation(video_path)
                break
    else:
        # Use processed_videos first (already corrected), fall back to original
        for ext in ProjectService.get_allowed_video_extensions(with_dot=True):
            test_path = os.path.join(processed_dir, video_name + ext)
            if os.path.exists(test_path):
                video_path = test_path
                rotation = 0  # Already corrected
                break

        # Fall back to original with rotation
        if not video_path:
            for ext in ProjectService.get_allowed_video_extensions(with_dot=True):
                test_path = os.path.join(video_dir, video_name + ext)
                if os.path.exists(test_path):
                    video_path = test_path
                    rotation = VideoService.get_video_rotation(video_path)
                    break
    
    if not video_path:
        return "Video not found", 404
    
    frame_bytes = VideoService.extract_frame(video_path, frame_num, rotation=rotation)
    if frame_bytes:
        return Response(frame_bytes, mimetype='image/jpeg')
    return "Could not extract frame", 500

@bp.route('/project/<name>/viz/skeleton/<video_name>')
@login_required
def viz_skeleton_frame(name, video_name):
    """Serve a frame with skeleton overlay."""
    from app.services.visualization_service import VisualizationService
    frame_num = request.args.get('frame', 0, type=int)
    
    frame_bytes = VisualizationService.generate_skeleton_frame(session['username'], name, video_name, frame_num)
    if frame_bytes:
        return Response(frame_bytes, mimetype='image/jpeg')
    return "Could not generate skeleton frame", 500

@bp.route('/project/<name>/viz/smoothing/<video_name>')
@login_required
def viz_smoothing_plot(name, video_name):
    """Serve a smoothing comparison plot."""
    from app.services.visualization_service import VisualizationService
    keypoint = request.args.get('keypoint', 10, type=int)
    axis = request.args.get('axis', 'y')
    
    plot_bytes = VisualizationService.generate_smoothing_plot(session['username'], name, video_name, keypoint, axis)
    if plot_bytes:
        return Response(plot_bytes, mimetype='image/png')
    return "Could not generate plot", 500

@bp.route('/project/<name>/viz/detection/<video_name>')
@login_required
def viz_detection_info(name, video_name):
    """Get patient detection info as JSON."""
    from app.services.visualization_service import VisualizationService
    import json
    
    info = VisualizationService.get_patient_detection_info(session['username'], name, video_name)
    if info:
        return Response(json.dumps(info), mimetype='application/json')
    return Response(json.dumps({'error': 'No detection data'}), mimetype='application/json'), 404

@bp.route('/project/<name>/viz/patient/<video_name>')
@login_required
def viz_patient_frame(name, video_name):
    """Serve a frame showing only the detected patient's skeleton."""
    from app.services.visualization_service import VisualizationService
    frame_num = request.args.get('frame', 0, type=int)
    person_id = request.args.get('person_id', type=int) # Optional person_id

    frame_bytes = VisualizationService.generate_patient_frame(
        session['username'], name, video_name, frame_num, target_pid=person_id
    )
    if frame_bytes:
        return Response(frame_bytes, mimetype='image/jpeg')
    return "Could not generate patient frame", 500

# Patient detection and quality routes

@bp.route('/project/<name>/tracking_report/<video_name>')
@login_required
def tracking_report(name, video_name):
    """Get tracking quality report for a specific video.

    This endpoint provides detailed analysis of person tracking including:
    - Confidence scores for each detected person
    - Gap detection (where person went out of frame)
    - Quality scores and recommendations

    Query params:
        raw: If 'true', shows raw OpenPose output instead of smoothed data
    """
    try:
        from app.services.visualization_service import VisualizationService

        report = VisualizationService.get_tracking_quality_report(
            session['username'],
            name,
            video_name
        )

        if report:
            return report
        else:
            return {
                'error': 'No tracking data available',
                'message': f'Please run keypoint extraction for {video_name} first.',
                'video_name': video_name
            }
    except Exception as e:
        current_app.logger.error(f"Error generating tracking report: {e}")
        return {
            'error': 'Tracking report generation failed',
            'message': str(e)
        }

@bp.route('/project/<name>/tracking_report')
@login_required
def project_tracking_report(name):
    """Get tracking quality report for all videos in a project."""
    try:
        from app.services.visualization_service import VisualizationService
        from app.services.project_service import ProjectService

        if not ProjectService.get_project(session['username'], name):
            return jsonify({'error': 'Project not found'}), 404
        project_path = ProjectService.get_project_path(session['username'], name)

        reports = {}
        video_dir = os.path.join(project_path, 'processed_videos')

        if os.path.exists(video_dir):
            videos = [f for f in os.listdir(video_dir) if f.lower().endswith(ProjectService.get_allowed_video_extensions(with_dot=True))]
            for video in videos:
                report = VisualizationService.get_tracking_quality_report(
                    session['username'],
                    name,
                    os.path.splitext(video)[0]
                )
                if report:
                    reports[video] = report

        return jsonify(reports)
    except Exception as e:
        current_app.logger.error(f"Error generating project tracking report: {e}")
        return jsonify({'error': 'Tracking report generation failed'}), 500

@bp.route('/project/<name>/select_patient/<int:person_id>', methods=['POST'])
@login_required
def select_patient(name, person_id):
    """Manually select a specific person as the patient."""
    try:
        if not ProjectService.get_project(session['username'], name):
            return jsonify({'success': False, 'error': 'Project not found'}), 404
        if ProjectService.project_has_active_run(session['username'], name):
            return jsonify({'success': False, 'error': 'Stop the active workflow job before changing subject selection.'}), 409
        video_name = request.args.get('video_name')

        if video_name:
            safe_video_name = os.path.splitext(video_name)[0]
            ProjectService.set_patient_selection(session['username'], name, person_id, video_name=safe_video_name)
            message = f'Person ID {person_id} selected for video {video_name}'
        else:
            ProjectService.set_patient_selection(session['username'], name, person_id)
            message = f'Person ID {person_id} selected as global project patient'
        ProjectService.mark_patient_selection_updated(session['username'], name)

        return {
            'success': True,
            'patient_id': person_id,
            'message': message
        }

    except Exception as e:
        current_app.logger.error(f"Error in select_patient: {e}")
        return {
            'success': False,
            'error': str(e)
        }

@bp.route('/project/<name>/reset_patient_selection', methods=['POST'])
@login_required
def reset_patient_selection(name):
    """Reset patient selection to automatic detection."""
    try:
        if not ProjectService.get_project(session['username'], name):
            return jsonify({'success': False, 'error': 'Project not found'}), 404
        if ProjectService.project_has_active_run(session['username'], name):
            return jsonify({'success': False, 'error': 'Stop the active workflow job before changing subject selection.'}), 409
        video_name = request.args.get('video_name')
        if video_name:
            safe_video_name = os.path.splitext(video_name)[0]
            changed = ProjectService.reset_patient_selection(session['username'], name, video_name=safe_video_name)
            if changed:
                ProjectService.mark_patient_selection_updated(session['username'], name)
                return {'success': True, 'message': f'Reset selection for {video_name}'}
        else:
            changed = ProjectService.reset_patient_selection(session['username'], name)
            if changed:
                ProjectService.mark_patient_selection_updated(session['username'], name)
                return {'success': True, 'message': 'Reset all patient selections to automatic detection'}

        return {'success': True, 'message': 'No manual selection to reset'}
    except Exception as e:
        return {'success': False, 'error': str(e)}


@bp.route('/project/<name>/gap_analysis/<video_name>')
@login_required
def gap_analysis(name, video_name):
    """Get detailed gap analysis for a specific video.

    Shows all tracking gaps for each detected person including:
    - Gap start/end positions
    - Gap lengths
    - Which gaps are considered "long" (potentially problematic)

    This helps identify where person tracking breaks down.
    """
    try:
        from app.services.visualization_service import VisualizationService

        report = VisualizationService.get_gap_analysis_report(
            session['username'],
            name,
            video_name
        )

        if report:
            return report
        else:
            return {
                'error': 'No data available',
                'message': f'Please run keypoint extraction for {video_name} first.'
            }

    except Exception as e:
        current_app.logger.error(f"Error generating gap analysis: {e}")
        return {
            'error': 'Gap analysis generation failed',
            'message': str(e)
        }

@bp.route('/project/<name>/videos')
@login_required
def list_project_videos(name):
    """List all videos in a project with their tracking quality summaries."""
    try:
        from app.services.visualization_service import VisualizationService
        from app.services.project_service import ProjectService

        if not ProjectService.get_project(session['username'], name):
            return jsonify({'error': 'Project not found'}), 404
        project_path = ProjectService.get_project_path(session['username'], name)

        videos = []

        # Get all videos from processed_videos
        video_dir = os.path.join(project_path, 'processed_videos')
        if os.path.exists(video_dir):
            for video in os.listdir(video_dir):
                if video.lower().endswith(ProjectService.get_allowed_video_extensions(with_dot=True)):
                    video_name = os.path.splitext(video)[0]
                    # Get tracking report for this video
                    report = VisualizationService.get_tracking_quality_report(
                        session['username'],
                        name,
                        video_name
                    )

                    video_info = {
                        'name': video_name,
                        'file': video,
                        'status': 'processing',
                        'quality_score': None,
                        'recommended_patient_id': None,
                        'warnings': None,
                        'report': report
                    }

                    if report:
                        video_info['status'] = 'analyzed'
                        video_info['quality_score'] = report.get('quality_score')
                        video_info['recommended_patient_id'] = report.get('recommended_patient_id')
                        video_info['warnings'] = report.get('warnings')

                    videos.append(video_info)

        return videos if videos else []

    except Exception as e:
        current_app.logger.error(f"Error listing project videos: {e}")
        return []

# Additional visualization routes

@bp.route('/project/<name>/tracking_reports')
@login_required
def view_all_tracking_reports(name):
    """View all tracking reports in a table layout."""
    project = ProjectService.get_project(session['username'], name)
    if not project:
        flash('Project not found', 'danger')
        return redirect(url_for('main.index'))

    return render_template('steps/tracking_reports.html',
                          project=project,
                          active_step='tracking_reports')

@bp.route('/project/<name>/tracking_reports/<video_name>')
@login_required
def view_tracking_report(name, video_name):
    """Render the tracking quality report page for a single video."""
    project = ProjectService.get_project(session['username'], name)
    if not project:
        flash('Project not found', 'danger')
        return redirect(url_for('main.index'))

    return render_template('tracking_report.html',
                           project=project,
                           video_name=video_name,
                           active_step='tracking_reports')

@bp.route('/project/<name>/gap_analysis_view/<video_name>')
@login_required
def gap_analysis_view(name, video_name):
    """View gap analysis report for a specific video."""
    report = VisualizationService.get_gap_analysis_report(
        session['username'],
        name,
        video_name
    )

    if report:
        return render_template('steps/gap_analysis.html',
                              project=ProjectService.get_project(session['username'], name),
                              video_name=video_name,
                              report=report,
                              active_step='gap_analysis')
    else:
        return redirect(url_for('main.project_keypoints', name=name))

@bp.route('/project/<name>/detection_info/<video_name>')
@login_required
def detection_info_view(name, video_name):
    """View patient detection info for a specific video."""
    info = VisualizationService.get_patient_detection_info(session['username'], name, video_name)

    if info:
        return render_template('steps/detection_info.html',
                              project=ProjectService.get_project(session['username'], name),
                              video_name=video_name,
                              info=info,
                              active_step='detection_info')
    else:
        return redirect(url_for('main.project_keypoints', name=name))

# Patient selection routes

@bp.route('/project/<name>/patient_selection')
@login_required
def patient_selection_overview(name):
    project = ProjectService.get_project(session['username'], name)
    if not project:
        flash('Project not found', 'danger')
        return redirect(url_for('main.index'))

    videos = list_project_videos(name) or []
    manifest = ProjectService.load_patient_selection(session['username'], name) or {}
    video_patients = manifest.get('video_patients', {})

    normalized_videos = []
    for video in videos:
        video_name = video.get('name')
        manual_selection = video_patients.get(video_name, {}) if video_name else {}
        normalized_videos.append({
            **video,
            'manual_patient_id': manual_selection.get('selected_id'),
            'manually_selected': video_name in video_patients,
        })

    normalized_videos.sort(key=lambda item: item.get('name', '').lower())

    return render_template(
        'steps/patient_selection_overview.html',
        project=project,
        videos=normalized_videos,
        project_patient_id=manifest.get('project_patient_id'),
        active_step='patient_selection'
    )

@bp.route('/project/<name>/patient_selection/<video_name>')
@login_required
def patient_selection(name, video_name):
    """View page for selecting a patient for a specific video.

    Allows users to visually select which detected person should be analyzed
    for dystonia, based on tracking quality metrics.
    """
    project = ProjectService.get_project(session['username'], name)
    if not project:
        flash('Project not found', 'danger')
        return redirect(url_for('main.index'))

    return render_template('steps/patient_selection.html',
                          project=project,
                          video_name=video_name,
                          active_step='patient_selection')
