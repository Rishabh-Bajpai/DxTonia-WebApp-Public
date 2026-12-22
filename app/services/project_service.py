import os
import json
import logging
import math
import shutil
import re
import tempfile
import threading
import time
import copy
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from flask import current_app
from rq.exceptions import NoSuchJobError
from rq.job import Job
from werkzeug.utils import secure_filename

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

from app import monitoring
from app.queue import create_redis_connection

ACTIVE_QUEUE_JOB_STATUSES = {'queued', 'running', 'started', 'deferred', 'scheduled'}
DEFAULT_WORKFLOW_RUN_HISTORY_LIMIT = 50
DEFAULT_CHUNK_UPLOAD_MAX_AGE_SECONDS = 48 * 60 * 60

INVALID_PROJECT_NAME_PATTERN = re.compile(r'[<>:"/\\|?*\x00-\x1F]')
UPLOAD_ID_PATTERN = re.compile(r'^upload-\d+-[0-9a-f]{8}$')
_THREAD_LOCKS_GUARD = threading.Lock()
_PROJECT_THREAD_LOCKS = {}
WINDOWS_RESERVED_NAMES = {
    'CON', 'PRN', 'AUX', 'NUL',
    'COM1', 'COM2', 'COM3', 'COM4', 'COM5', 'COM6', 'COM7', 'COM8', 'COM9',
    'LPT1', 'LPT2', 'LPT3', 'LPT4', 'LPT5', 'LPT6', 'LPT7', 'LPT8', 'LPT9'
}
class ProjectService:
    def __init__(self):
        pass

    @staticmethod
    def _parse_iso_timestamp(value):
        if not value:
            return None
        try:
            return datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _calculate_duration_seconds(started_at=None, finished_at=None):
        started = ProjectService._parse_iso_timestamp(started_at)
        finished = ProjectService._parse_iso_timestamp(finished_at)
        if not started or not finished:
            return None
        return max(0.0, round((finished - started).total_seconds(), 3))

    @staticmethod
    def _summary_cache_store():
        cache = current_app.config.get('_PROJECT_SUMMARY_CACHE')
        if not isinstance(cache, dict):
            cache = {}
            current_app.config['_PROJECT_SUMMARY_CACHE'] = cache
        return cache

    @staticmethod
    def _summary_cache_key(username, project_name):
        return f'{username}:{project_name}'

    @staticmethod
    def _path_mtime(path):
        try:
            return os.path.getmtime(path)
        except OSError:
            return None

    @staticmethod
    def _project_summary_fingerprint(username, project_name):
        project_path = ProjectService.get_project_path(username, project_name)
        videos_dir = os.path.join(project_path, 'videos')
        return (
            ProjectService._path_mtime(project_path),
            ProjectService._path_mtime(os.path.join(project_path, 'config.json')),
            ProjectService._path_mtime(ProjectService._workflow_state_path(username, project_name)),
            ProjectService._path_mtime(os.path.join(project_path, 'patient_selection.json')),
            ProjectService._path_mtime(ProjectService.get_results_file_path(username, project_name)),
            ProjectService._path_mtime(videos_dir),
        )

    @staticmethod
    def _invalidate_project_summary_cache(username, project_name=None):
        cache = ProjectService._summary_cache_store()
        if project_name is None:
            prefix = f'{username}:'
            for key in list(cache.keys()):
                if key.startswith(prefix):
                    cache.pop(key, None)
            return
        cache.pop(ProjectService._summary_cache_key(username, project_name), None)

    @staticmethod
    def log_operational_event(event, level='info', **fields):
        payload = {'event': event, 'timestamp': datetime.now().isoformat()}
        payload.update({key: value for key, value in fields.items() if value is not None})
        logger = current_app.logger if current_app else logging.getLogger(__name__)
        log_method = getattr(logger, level, logger.info)
        log_method(json.dumps(payload, sort_keys=True, default=str))

    @staticmethod
    def _default_workflow_summary():
        return {
            'archived_run_count': 0,
            'step_stats': {},
            'recent_failures': [],
        }

    @staticmethod
    def _normalize_workflow_summary(summary):
        normalized = summary if isinstance(summary, dict) else {}
        merged = ProjectService._default_workflow_summary()
        merged.update({key: normalized.get(key) for key in merged.keys()})
        merged['step_stats'] = merged.get('step_stats') or {}
        merged['recent_failures'] = merged.get('recent_failures') or []
        return merged

    @staticmethod
    def _record_failure_in_summary(summary, run_record, limit=10):
        failure_entry = {
            'step': run_record.get('step') or 'unknown',
            'job_id': run_record.get('job_id') or run_record.get('run_id'),
            'finished_at': run_record.get('finished_at') or run_record.get('started_at') or run_record.get('queued_at'),
            'error_category': run_record.get('error_category') or 'unknown',
        }
        recent_failures = [
            item for item in summary.get('recent_failures', [])
            if (item.get('job_id'), item.get('step')) != (failure_entry['job_id'], failure_entry['step'])
        ]
        recent_failures.append(failure_entry)
        recent_failures.sort(key=lambda item: item.get('finished_at') or '', reverse=True)
        summary['recent_failures'] = recent_failures[:limit]

    @staticmethod
    def _archive_run_record_into_summary(summary, run_record):
        status = ProjectService._normalize_workflow_status(run_record.get('status'))
        if status not in {'completed', 'failed', 'cancelled'}:
            return summary

        step_name = run_record.get('step') or 'unknown'
        step_stats = summary.setdefault('step_stats', {})
        bucket = step_stats.setdefault(step_name, {
            'status_counts': {},
            'duration_total_seconds': 0.0,
            'duration_run_count': 0,
            'latest_duration_seconds': None,
            'latest_finished_at': None,
            'latest_status': None,
        })
        bucket['status_counts'][status] = int(bucket['status_counts'].get(status, 0)) + 1

        duration_seconds = ProjectService._calculate_duration_seconds(
            run_record.get('started_at'),
            run_record.get('finished_at'),
        )
        if duration_seconds is not None:
            bucket['duration_total_seconds'] = float(bucket.get('duration_total_seconds', 0.0)) + duration_seconds
            bucket['duration_run_count'] = int(bucket.get('duration_run_count', 0)) + 1
            latest_finished_at = run_record.get('finished_at') or ''
            if latest_finished_at >= (bucket.get('latest_finished_at') or ''):
                bucket['latest_finished_at'] = latest_finished_at
                bucket['latest_duration_seconds'] = duration_seconds
                bucket['latest_status'] = status

        if status == 'failed':
            ProjectService._record_failure_in_summary(summary, run_record)

        summary['archived_run_count'] = int(summary.get('archived_run_count', 0)) + 1
        return summary

    @staticmethod
    def _compact_workflow_run_history(state):
        summary = ProjectService._normalize_workflow_summary(state.get('workflow_summary'))
        run_history = list(state.get('run_history') or [])
        if not run_history:
            state['workflow_summary'] = summary
            return state

        max_history = int(current_app.config.get('WORKFLOW_RUN_HISTORY_LIMIT', DEFAULT_WORKFLOW_RUN_HISTORY_LIMIT) or DEFAULT_WORKFLOW_RUN_HISTORY_LIMIT)
        if max_history < 1:
            max_history = 1

        unfinished = [run for run in run_history if not run.get('finished_at')]
        finished = [run for run in run_history if run.get('finished_at')]
        keep_finished_count = max(0, max_history - len(unfinished))
        if keep_finished_count == 0:
            archived_runs = finished
        elif keep_finished_count < len(finished):
            archived_runs = finished[:-keep_finished_count]
        else:
            archived_runs = []
        archived_run_ids = {id(run) for run in archived_runs}

        for run_record in archived_runs:
            ProjectService._archive_run_record_into_summary(summary, run_record)

        state['run_history'] = [run for run in run_history if id(run) not in archived_run_ids]
        state['workflow_summary'] = summary
        return state

    @staticmethod
    def get_projects_dir(username):
        user_dir = os.path.join(current_app.config['OUTPUT_FOLDER'], username)
        os.makedirs(user_dir, exist_ok=True)
        return user_dir

    @staticmethod
    def get_allowed_video_extensions(with_dot=False):
        extensions = current_app.config.get('ALLOWED_VIDEO_EXTENSIONS', ('mp4', 'mov', 'avi', 'm4v'))
        normalized = tuple(str(ext).lower().lstrip('.') for ext in extensions)
        if with_dot:
            return tuple(f'.{ext}' for ext in normalized)
        return normalized

    @staticmethod
    def format_bytes(byte_count):
        size = float(max(0, int(byte_count or 0)))
        units = ['B', 'KB', 'MB', 'GB', 'TB']
        for unit in units:
            if size < 1024 or unit == units[-1]:
                if unit == 'B':
                    return f'{int(size)} {unit}'
                return f'{size:.1f} {unit}'
            size /= 1024

    @staticmethod
    def get_user_project_count(username):
        projects_dir = ProjectService.get_projects_dir(username)
        return sum(1 for name in os.listdir(projects_dir) if os.path.isdir(os.path.join(projects_dir, name)))

    @staticmethod
    def get_user_storage_usage(username):
        total_bytes = 0
        projects_dir = ProjectService.get_projects_dir(username)
        for root, _, files in os.walk(projects_dir):
            for filename in files:
                path = os.path.join(root, filename)
                try:
                    total_bytes += os.path.getsize(path)
                except OSError:
                    continue
        return total_bytes

    @staticmethod
    def get_storage_limits():
        return {
            'max_projects_per_user': current_app.config.get('MAX_PROJECTS_PER_USER', 50),
            'max_total_storage_bytes_per_user': current_app.config.get('MAX_TOTAL_STORAGE_BYTES_PER_USER', 20 * 1024 * 1024 * 1024),
            'max_upload_bytes_per_file': current_app.config.get('MAX_UPLOAD_BYTES_PER_FILE', 4 * 1024 * 1024 * 1024),
            'max_request_bytes': current_app.config.get('MAX_CONTENT_LENGTH')
        }

    @staticmethod
    def get_storage_cleanup_settings():
        min_age_hours = max(1, int(current_app.config.get('STORAGE_CLEANUP_MIN_AGE_HOURS', 24) or 24))
        return {
            'min_age_hours': min_age_hours,
            'min_age_seconds': min_age_hours * 3600,
        }

    @staticmethod
    def get_user_quota_summary(username):
        limits = ProjectService.get_storage_limits()
        project_count = ProjectService.get_user_project_count(username)
        storage_usage = ProjectService.get_user_storage_usage(username)
        return {
            'project_count': project_count,
            'storage_usage_bytes': storage_usage,
            'project_limit': limits['max_projects_per_user'],
            'storage_limit_bytes': limits['max_total_storage_bytes_per_user'],
            'remaining_project_slots': max(0, limits['max_projects_per_user'] - project_count),
            'remaining_storage_bytes': max(0, limits['max_total_storage_bytes_per_user'] - storage_usage)
        }

    @staticmethod
    def ensure_project_creation_allowed(username):
        quota = ProjectService.get_user_quota_summary(username)
        if quota['project_count'] >= quota['project_limit']:
            project_label = 'project' if quota['project_limit'] == 1 else 'projects'
            raise ValueError(
                f'You have reached your project limit ({quota["project_limit"]} {project_label}). '
                'Delete an older project before creating a new one.'
            )

    @staticmethod
    def ensure_storage_available(username, additional_bytes=0):
        quota = ProjectService.get_user_quota_summary(username)
        requested_bytes = max(0, int(additional_bytes or 0))
        if quota['storage_usage_bytes'] + requested_bytes > quota['storage_limit_bytes']:
            raise ValueError(
                'You do not have enough storage space for this upload. '
                f'You are using {ProjectService.format_bytes(quota["storage_usage_bytes"])} of '
                f'{ProjectService.format_bytes(quota["storage_limit_bytes"])}. '
                'Delete older projects or uploaded videos and try again.'
            )

    @staticmethod
    def _validate_single_segment(value, label='Identifier'):
        raw = str(value or '')
        if not raw or raw in {'.', '..'} or '\x00' in raw:
            raise ValueError(f'{label} is invalid')
        separators = [os.sep, '/', '\\']
        if os.altsep:
            separators.append(os.altsep)
        if any(sep in raw for sep in separators):
            raise ValueError(f'{label} is invalid')
        return raw

    @staticmethod
    def _validate_upload_id(upload_id):
        raw = ProjectService._validate_single_segment(upload_id, label='Upload session ID')
        if not UPLOAD_ID_PATTERN.match(raw):
            raise ValueError('Upload session not found')
        return raw

    @staticmethod
    def _ensure_within_directory(base_dir, target_path, label='Path'):
        base_real = os.path.realpath(base_dir)
        target_real = os.path.realpath(target_path)
        if os.path.commonpath([base_real, target_real]) != base_real or target_real == base_real:
            raise ValueError(f'{label} is invalid')
        return target_real

    @staticmethod
    @contextmanager
    def _workflow_lock(username, project_name):
        lock_key = f'{username}:{project_name}'
        with _THREAD_LOCKS_GUARD:
            thread_lock = _PROJECT_THREAD_LOCKS.setdefault(lock_key, threading.RLock())
        with thread_lock:
            lock_file = None
            try:
                project_path = ProjectService.get_project_path(username, project_name)
                if fcntl is not None and os.path.isdir(project_path):
                    lock_path = os.path.join(project_path, '.workflow.lock')
                    lock_file = open(lock_path, 'a+')
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                yield
            finally:
                if lock_file is not None:
                    try:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                    lock_file.close()

    @staticmethod
    def _chunk_upload_size_bytes():
        return max(1, int(current_app.config.get('CHUNK_UPLOAD_BYTES', 8 * 1024 * 1024) or 8 * 1024 * 1024))

    @staticmethod
    def get_project_path(username, project_name):
        valid_name = ProjectService._validate_project_name(project_name)
        projects_dir = ProjectService.get_projects_dir(username)
        candidate = os.path.join(projects_dir, valid_name)
        return ProjectService._ensure_within_directory(projects_dir, candidate, label='Project name')

    @staticmethod
    def get_uploads_dir(username, project_name):
        return os.path.join(ProjectService.get_project_path(username, project_name), 'uploads')

    @staticmethod
    def get_incomplete_uploads_dir(username, project_name, create=False):
        path = os.path.join(ProjectService.get_uploads_dir(username, project_name), 'incomplete')
        if create:
            os.makedirs(path, exist_ok=True)
        return path

    @staticmethod
    def get_upload_session_dir(username, project_name, upload_id, create=False):
        safe_upload_id = ProjectService._validate_upload_id(upload_id)
        incomplete_dir = ProjectService.get_incomplete_uploads_dir(username, project_name, create=create)
        candidate = os.path.join(incomplete_dir, safe_upload_id)
        return ProjectService._ensure_within_directory(incomplete_dir, candidate, label='Upload session ID')

    @staticmethod
    def get_upload_manifest_path(username, project_name, upload_id):
        return os.path.join(ProjectService.get_upload_session_dir(username, project_name, upload_id), 'manifest.json')

    @staticmethod
    def _default_upload_manifest(upload_id, filename, file_size, chunk_size, total_chunks):
        now = datetime.now().isoformat()
        return {
            'upload_id': upload_id,
            'filename': filename,
            'file_size': int(file_size),
            'chunk_size': int(chunk_size),
            'total_chunks': int(total_chunks),
            'uploaded_chunks': [],
            'status': 'initialized',
            'created_at': now,
            'updated_at': now,
            'completed_at': None,
        }

    @staticmethod
    def _normalize_upload_manifest(manifest):
        if not isinstance(manifest, dict):
            return None

        try:
            upload_id = str(manifest.get('upload_id') or '').strip()
            filename = str(manifest.get('filename') or '').strip()
            file_size = max(0, int(manifest.get('file_size') or 0))
            chunk_size = max(1, int(manifest.get('chunk_size') or 1))
            total_chunks = max(1, int(manifest.get('total_chunks') or 1))
        except (TypeError, ValueError):
            return None

        normalized = ProjectService._default_upload_manifest(upload_id, filename, file_size, chunk_size, total_chunks)
        normalized.update(manifest)
        uploaded_chunks = []
        for chunk_index in manifest.get('uploaded_chunks') or []:
            try:
                parsed = int(chunk_index)
            except (TypeError, ValueError):
                continue
            if 0 <= parsed < total_chunks and parsed not in uploaded_chunks:
                uploaded_chunks.append(parsed)
        normalized['uploaded_chunks'] = sorted(uploaded_chunks)
        normalized['status'] = str(manifest.get('status') or normalized['status'])
        normalized['created_at'] = manifest.get('created_at') or normalized['created_at']
        normalized['updated_at'] = manifest.get('updated_at') or normalized['updated_at']
        normalized['completed_at'] = manifest.get('completed_at')
        return normalized

    @staticmethod
    def load_upload_manifest(username, project_name, upload_id):
        manifest_path = ProjectService.get_upload_manifest_path(username, project_name, upload_id)
        if not os.path.exists(manifest_path):
            return None
        return ProjectService._normalize_upload_manifest(ProjectService._read_json_file(manifest_path, default=None))

    @staticmethod
    def save_upload_manifest(username, project_name, upload_id, manifest):
        normalized = ProjectService._normalize_upload_manifest(manifest)
        if normalized is None:
            raise ValueError('Upload manifest is invalid')
        normalized['updated_at'] = datetime.now().isoformat()
        manifest_path = ProjectService.get_upload_manifest_path(username, project_name, upload_id)
        ProjectService._write_json_file(manifest_path, normalized, indent=2)
        return normalized

    @staticmethod
    def _iter_upload_manifests(username, project_name):
        uploads_root = ProjectService.get_incomplete_uploads_dir(username, project_name)
        if not os.path.isdir(uploads_root):
            return
        for upload_id in os.listdir(uploads_root):
            session_dir = os.path.join(uploads_root, upload_id)
            if not os.path.isdir(session_dir):
                continue
            manifest = ProjectService.load_upload_manifest(username, project_name, upload_id)
            if manifest is None:
                continue
            yield upload_id, manifest

    @staticmethod
    def cleanup_stale_incomplete_uploads(username, project_name, max_age_seconds=None):
        age_limit = max(1, int(max_age_seconds or DEFAULT_CHUNK_UPLOAD_MAX_AGE_SECONDS))
        now_ts = time.time()
        removed = []
        for upload_id, manifest in ProjectService._iter_upload_manifests(username, project_name):
            updated_at = ProjectService._parse_iso_timestamp(manifest.get('updated_at'))
            age_seconds = now_ts - updated_at.timestamp() if updated_at else age_limit + 1
            if age_seconds <= age_limit:
                continue
            session_dir = ProjectService.get_upload_session_dir(username, project_name, upload_id)
            shutil.rmtree(session_dir, ignore_errors=True)
            removed.append(upload_id)
        return removed

    @staticmethod
    def find_matching_upload(username, project_name, filename, file_size, chunk_size, total_chunks):
        for upload_id, manifest in ProjectService._iter_upload_manifests(username, project_name):
            if manifest.get('status') == 'completed':
                continue
            if manifest.get('filename') != filename:
                continue
            if int(manifest.get('file_size') or 0) != int(file_size):
                continue
            if int(manifest.get('chunk_size') or 0) != int(chunk_size):
                continue
            if int(manifest.get('total_chunks') or 0) != int(total_chunks):
                continue
            return upload_id, manifest
        return None, None

    @staticmethod
    def init_chunked_upload(username, project_name, filename, file_size, chunk_size, total_chunks):
        project = ProjectService.get_project(username, project_name)
        if not project:
            raise ValueError('Project not found')

        if ProjectService.project_has_active_run(username, project_name):
            raise ValueError('Stop the active workflow job before uploading videos.')

        safe_filename = secure_filename(filename or '')
        if not safe_filename:
            raise ValueError('Filename is invalid')
        if not safe_filename.lower().endswith(ProjectService.get_allowed_video_extensions(with_dot=True)):
            raise ValueError('Only video files in the supported formats can be uploaded.')

        try:
            file_size = int(file_size)
            chunk_size = int(chunk_size)
            total_chunks = int(total_chunks)
        except (TypeError, ValueError):
            raise ValueError('Upload metadata is invalid')

        if file_size <= 0 or chunk_size <= 0 or total_chunks <= 0:
            raise ValueError('Upload metadata is invalid')

        max_file_size = current_app.config.get('MAX_UPLOAD_BYTES_PER_FILE') or 0
        if max_file_size and file_size > max_file_size:
            raise ValueError(
                f'"{safe_filename}" is larger than the per-file upload limit of '
                f'{ProjectService.format_bytes(max_file_size)}. '
                'Choose a smaller file or split it into a shorter video before uploading.'
            )

        max_chunk_size = ProjectService._chunk_upload_size_bytes()
        if max_file_size:
            max_chunk_size = min(max_chunk_size, max_file_size)
        if chunk_size > max_chunk_size:
            raise ValueError('Chunk size exceeds server limit')
        if total_chunks != math.ceil(file_size / chunk_size):
            raise ValueError('Upload metadata is invalid')

        ProjectService.cleanup_stale_incomplete_uploads(username, project_name)
        upload_id, existing = ProjectService.find_matching_upload(username, project_name, safe_filename, file_size, chunk_size, total_chunks)
        if existing is not None:
            return existing

        ProjectService.ensure_storage_available(username, file_size)
        upload_id = secure_filename(f'upload-{int(time.time() * 1000)}-{os.urandom(4).hex()}')
        session_dir = ProjectService.get_upload_session_dir(username, project_name, upload_id, create=True)
        os.makedirs(session_dir, exist_ok=True)
        manifest = ProjectService._default_upload_manifest(upload_id, safe_filename, file_size, chunk_size, total_chunks)
        ProjectService.save_upload_manifest(username, project_name, upload_id, manifest)
        ProjectService.append_log(username, project_name, f'Initialized chunked upload for {safe_filename} ({ProjectService.format_bytes(file_size)}).')
        return manifest

    @staticmethod
    def get_upload_chunk_path(username, project_name, upload_id, chunk_index):
        return os.path.join(ProjectService.get_upload_session_dir(username, project_name, upload_id), f'chunk_{int(chunk_index):06d}.part')

    @staticmethod
    def store_upload_chunk(username, project_name, upload_id, chunk_index, file_storage):
        manifest = ProjectService.load_upload_manifest(username, project_name, upload_id)
        if manifest is None:
            raise ValueError('Upload session not found')

        if manifest.get('status') == 'completed':
            return manifest

        try:
            chunk_index = int(chunk_index)
        except (TypeError, ValueError):
            raise ValueError('Chunk index is invalid')

        if chunk_index < 0 or chunk_index >= int(manifest['total_chunks']):
            raise ValueError('Chunk index is invalid')
        if file_storage is None or file_storage.filename == '':
            raise ValueError('Chunk payload is missing')

        chunk_path = ProjectService.get_upload_chunk_path(username, project_name, upload_id, chunk_index)
        temp_chunk_path = f'{chunk_path}.{os.urandom(4).hex()}.tmp'
        try:
            file_storage.save(temp_chunk_path)
            chunk_size = os.path.getsize(temp_chunk_path)
            max_chunk_size = int(manifest['chunk_size'])
            is_last_chunk = chunk_index == int(manifest['total_chunks']) - 1
            if chunk_size <= 0 or chunk_size > max_chunk_size or (not is_last_chunk and chunk_size != max_chunk_size):
                raise ValueError('Chunk size is invalid')
            existing_chunk_size = os.path.getsize(chunk_path) if os.path.exists(chunk_path) else 0
            delta_bytes = max(0, chunk_size - existing_chunk_size)
            if delta_bytes > 0:
                ProjectService.ensure_storage_available(username, delta_bytes)
            os.replace(temp_chunk_path, chunk_path)
        except OSError as exc:
            if os.path.exists(temp_chunk_path):
                os.remove(temp_chunk_path)
            raise ValueError('Unable to store upload chunk') from exc
        except ValueError:
            if os.path.exists(temp_chunk_path):
                os.remove(temp_chunk_path)
            raise

        uploaded_chunks = set(int(value) for value in manifest.get('uploaded_chunks') or [])
        uploaded_chunks.add(chunk_index)
        manifest['uploaded_chunks'] = sorted(uploaded_chunks)
        manifest['status'] = 'uploading'
        return ProjectService.save_upload_manifest(username, project_name, upload_id, manifest)

    @staticmethod
    def finalize_chunked_upload(username, project_name, upload_id):
        if ProjectService.project_has_active_run(username, project_name):
            raise ValueError('Stop the active workflow job before uploading videos.')

        manifest = ProjectService.load_upload_manifest(username, project_name, upload_id)
        if manifest is None:
            raise ValueError('Upload session not found')

        if manifest.get('status') == 'completed':
            return manifest

        expected_chunks = set(range(int(manifest['total_chunks'])))
        uploaded_chunks = set(int(value) for value in manifest.get('uploaded_chunks') or [])
        if uploaded_chunks != expected_chunks:
            raise ValueError('Upload is incomplete. Resume the upload and try again.')

        chunk_paths = [
            ProjectService.get_upload_chunk_path(username, project_name, upload_id, chunk_index)
            for chunk_index in range(int(manifest['total_chunks']))
        ]
        if any(not os.path.exists(path) for path in chunk_paths):
            raise ValueError('Upload is incomplete. Resume the upload and try again.')

        project_path = ProjectService.get_project_path(username, project_name)
        video_dir = os.path.join(project_path, 'videos')
        os.makedirs(video_dir, exist_ok=True)
        final_filename = secure_filename(manifest['filename'] or '')
        if not final_filename:
            raise ValueError('Filename is invalid')
        final_path = ProjectService._ensure_within_directory(
            video_dir, os.path.join(video_dir, final_filename), label='Filename'
        )
        temp_final_path = os.path.join(video_dir, f'.tmp_upload_{upload_id}.partial')
        total_written = 0

        try:
            with open(temp_final_path, 'wb') as assembled_file:
                for chunk_path in chunk_paths:
                    with open(chunk_path, 'rb') as chunk_file:
                        shutil.copyfileobj(chunk_file, assembled_file)
                    total_written += os.path.getsize(chunk_path)
                assembled_file.flush()
                os.fsync(assembled_file.fileno())

            expected_size = int(manifest['file_size'])
            if total_written != expected_size:
                raise ValueError('The uploaded file is incomplete or corrupted. Please try again.')

            os.replace(temp_final_path, final_path)
        except Exception:
            if os.path.exists(temp_final_path):
                os.remove(temp_final_path)
            raise

        session_dir = ProjectService.get_upload_session_dir(username, project_name, upload_id)
        shutil.rmtree(session_dir, ignore_errors=True)

        project = ProjectService.get_project(username, project_name)
        if project:
            project['video_count'] = ProjectService._count_project_videos(project_path)
            ProjectService.save_project_config(username, project_name, project)
        ProjectService.mark_videos_uploaded(username, project_name)
        ProjectService.append_log(username, project_name, f'Completed chunked upload for {final_filename}.')

        manifest['uploaded_chunks'] = sorted(expected_chunks)
        manifest['status'] = 'completed'
        manifest['completed_at'] = datetime.now().isoformat()
        return manifest

    @staticmethod
    def cancel_chunked_upload(username, project_name, upload_id):
        manifest = ProjectService.load_upload_manifest(username, project_name, upload_id)
        if manifest is None:
            return False
        session_dir = ProjectService.get_upload_session_dir(username, project_name, upload_id)
        shutil.rmtree(session_dir, ignore_errors=True)
        ProjectService.append_log(username, project_name, f'Cancelled chunked upload for {manifest.get("filename") or upload_id}.')
        return True

    @staticmethod
    def _validate_project_name(name):
        project_name = (name or '').strip()
        if not project_name:
            raise ValueError('Project name is required')

        if project_name in {'.', '..'}:
            raise ValueError('Project name is invalid')

        if len(project_name) > 120:
            raise ValueError('Project name is too long (max 120 characters)')

        if project_name.endswith('.') or project_name.endswith(' '):
            raise ValueError('Project name cannot end with a period or space')

        if INVALID_PROJECT_NAME_PATTERN.search(project_name):
            raise ValueError('Project name contains invalid characters')

        base_name = project_name.split('.')[0].upper()
        if base_name in WINDOWS_RESERVED_NAMES:
            raise ValueError('Project name is reserved by the operating system')

        invalid_tokens = [os.sep]
        if os.altsep:
            invalid_tokens.append(os.altsep)

        if '..' in project_name or any(token in project_name for token in invalid_tokens):
            raise ValueError('Project name contains invalid characters')

        return project_name

    @staticmethod
    def list_projects(username):
        return ProjectService.list_project_summaries(username)

    @staticmethod
    def _read_json_file(path, default=None):
        try:
            with open(path, 'r') as f:
                return json.load(f)
        except Exception:
            return {} if default is None else default

    @staticmethod
    def _safe_iso_from_timestamp(timestamp):
        try:
            return datetime.fromtimestamp(timestamp).isoformat()
        except Exception:
            return datetime.now().isoformat()

    @staticmethod
    def _default_project_config(project_name, project_path=None):
        created_at = datetime.now().isoformat()
        if project_path and os.path.exists(project_path):
            created_at = ProjectService._safe_iso_from_timestamp(os.path.getmtime(project_path))

        return {
            'name': project_name,
            'description': '',
            'created_at': created_at,
            'last_update': created_at,
            'status': 'created',
            'video_count': 0,
            'last_step': None
        }

    @staticmethod
    def _normalize_project_config(project_name, config=None, project_path=None):
        normalized = ProjectService._default_project_config(project_name, project_path)
        if isinstance(config, dict):
            normalized.update(config)

        normalized['name'] = project_name
        normalized['description'] = (normalized.get('description') or '').strip()
        normalized['created_at'] = normalized.get('created_at') or normalized['last_update']
        normalized['last_update'] = normalized.get('last_update') or normalized['created_at']

        try:
            normalized['video_count'] = max(0, int(normalized.get('video_count', 0) or 0))
        except (TypeError, ValueError):
            normalized['video_count'] = 0

        if project_path and os.path.exists(project_path):
            actual_video_count = ProjectService._count_project_videos(project_path)
            if actual_video_count != normalized['video_count']:
                normalized['video_count'] = actual_video_count

        return normalized

    @staticmethod
    def _default_patient_selection_manifest():
        return {
            'project_patient_id': 0,
            'video_patients': {},
            'last_updated': datetime.now().isoformat()
        }

    @staticmethod
    def _normalize_patient_selection_manifest(manifest):
        normalized = ProjectService._default_patient_selection_manifest()
        if not isinstance(manifest, dict):
            return normalized

        normalized['project_patient_id'] = manifest.get('project_patient_id', 0)
        video_patients = manifest.get('video_patients', {})
        normalized['video_patients'] = video_patients if isinstance(video_patients, dict) else {}
        normalized['last_updated'] = manifest.get('last_updated') or normalized['last_updated']
        return normalized

    @staticmethod
    def _atomic_write_text(path, content):
        directory = os.path.dirname(path)
        os.makedirs(directory, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(dir=directory, prefix='.tmp_', text=True)
        try:
            with os.fdopen(fd, 'w') as temp_file:
                temp_file.write(content)
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(temp_path, path)
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

    @staticmethod
    def _write_json_file(path, data, indent=2):
        ProjectService._atomic_write_text(path, json.dumps(data, indent=indent))

    @staticmethod
    def _build_cleanup_entry(output_root, path, artifact_type, reason, age_seconds=None, size_bytes=None):
        age_seconds = max(0, int(age_seconds or 0))
        size_bytes = max(0, int(size_bytes or 0))
        return {
            'path': path,
            'relative_path': os.path.relpath(path, output_root),
            'artifact_type': artifact_type,
            'reason': reason,
            'age_seconds': age_seconds,
            'age_hours': round(age_seconds / 3600, 2),
            'size_bytes': size_bytes,
            'size_label': ProjectService.format_bytes(size_bytes),
        }

    @staticmethod
    def _classify_storage_artifact(root, filename):
        if filename.startswith('.tmp_'):
            return 'atomic_temp_file', 'stale atomic-write temp file'

        if os.path.basename(root) == 'processed_videos' and filename.startswith('temp_'):
            return 'processed_video_temp_file', 'stale processed-video temp file'

        return None, None

    @staticmethod
    def inspect_stale_storage_artifacts(output_root=None, now_ts=None):
        root_path = output_root or current_app.config['OUTPUT_FOLDER']
        settings = ProjectService.get_storage_cleanup_settings()
        now_ts = time.time() if now_ts is None else now_ts
        report = {
            'root_path': root_path,
            'min_age_hours': settings['min_age_hours'],
            'min_age_seconds': settings['min_age_seconds'],
            'stale_candidates': [],
            'skipped': [],
            'errors': [],
        }

        if not os.path.exists(root_path):
            return report

        for root, _, files in os.walk(root_path):
            for filename in files:
                artifact_type, reason = ProjectService._classify_storage_artifact(root, filename)
                if not artifact_type:
                    continue

                path = os.path.join(root, filename)
                try:
                    stat_result = os.stat(path)
                except OSError as exc:
                    report['errors'].append({
                        'path': path,
                        'relative_path': os.path.relpath(path, root_path),
                        'reason': f'Could not inspect file: {exc}',
                    })
                    continue

                age_seconds = max(0, int(now_ts - stat_result.st_mtime))
                entry = ProjectService._build_cleanup_entry(
                    root_path,
                    path,
                    artifact_type,
                    reason,
                    age_seconds=age_seconds,
                    size_bytes=stat_result.st_size,
                )

                if age_seconds >= settings['min_age_seconds']:
                    report['stale_candidates'].append(entry)
                else:
                    entry['skip_reason'] = (
                        f'Newer than cleanup threshold ({entry["age_hours"]}h < {settings["min_age_hours"]}h)'
                    )
                    report['skipped'].append(entry)

        return report

    @staticmethod
    def cleanup_stale_storage_artifacts(dry_run=False, output_root=None, logger=None):
        report = ProjectService.inspect_stale_storage_artifacts(output_root=output_root)
        cleanup_logger = logger or current_app.logger
        removed = []

        for entry in report['stale_candidates']:
            cleanup_logger.info(
                'Storage cleanup %s %s (%s, %s old)',
                'would remove' if dry_run else 'removing',
                entry['relative_path'],
                entry['reason'],
                f'{entry["age_hours"]}h',
            )
            if dry_run:
                continue

            try:
                os.remove(entry['path'])
                removed.append(entry)
            except OSError as exc:
                report['errors'].append({
                    'path': entry['path'],
                    'relative_path': entry['relative_path'],
                    'reason': f'Could not remove file: {exc}',
                })

        for entry in report['skipped']:
            cleanup_logger.debug(
                'Storage cleanup skipped %s (%s)',
                entry['relative_path'],
                entry['skip_reason'],
            )

        report['removed'] = removed
        report['dry_run'] = dry_run
        report['stale_candidate_count'] = len(report['stale_candidates'])
        report['skipped_count'] = len(report['skipped'])
        report['removed_count'] = 0 if dry_run else len(removed)
        return report

    @staticmethod
    def _normalize_result_column_name(column_name):
        return re.sub(r'[^a-z0-9]+', '_', str(column_name).strip().lower()).strip('_')

    @staticmethod
    def _count_project_videos(project_path):
        allowed_extensions = set(ProjectService.get_allowed_video_extensions(with_dot=True))
        videos_dir = os.path.join(project_path, 'videos')
        if not os.path.exists(videos_dir):
            return 0

        count = 0
        for filename in os.listdir(videos_dir):
            _, extension = os.path.splitext(filename)
            if extension.lower() in allowed_extensions:
                count += 1
        return count

    @staticmethod
    def get_results_file_path(username, project_name):
        projects_dir = ProjectService.get_projects_dir(username)
        return os.path.join(projects_dir, project_name, 'dystonia_results.csv')

    @staticmethod
    def validate_results_file(username, project_name):
        results_path = ProjectService.get_results_file_path(username, project_name)
        validation = {
            'valid': False,
            'path': results_path,
            'reason': 'Results file not found',
            'row_count': 0,
            'columns': [],
            'normalized_columns': {}
        }

        if not os.path.exists(results_path) or os.path.getsize(results_path) == 0:
            return validation

        try:
            import pandas as pd

            df = pd.read_csv(results_path)
            columns = list(df.columns)
            validation['columns'] = columns

            normalized_columns = {
                ProjectService._normalize_result_column_name(column): column
                for column in columns
            }
            validation['normalized_columns'] = normalized_columns

            has_video_column = 'video' in normalized_columns or 'video_name' in normalized_columns
            has_result_column = any(
                key in normalized_columns
                for key in ('prediction', 'status', 'c_level', 'confidence', 'dystonia_detected', 'result_summary')
            )

            if not has_video_column or not has_result_column:
                validation['reason'] = 'Results file is missing required columns'
                return validation

            valid_rows = df.dropna(how='all')
            if valid_rows.empty:
                validation['reason'] = 'Results file has no usable rows'
                return validation

            validation['valid'] = True
            validation['reason'] = ''
            validation['row_count'] = len(valid_rows)
            return validation
        except Exception as exc:
            validation['reason'] = f'Could not parse results file: {exc}'
            return validation

    @staticmethod
    def create_project(username, name, description=""):
        ProjectService.ensure_project_creation_allowed(username)
        project_name = ProjectService._validate_project_name(name)
        project_description = (description or '').strip()
        projects_dir = ProjectService.get_projects_dir(username)
        project_path = os.path.join(projects_dir, project_name)
        
        if os.path.exists(project_path):
            raise ValueError("Project already exists")

        os.makedirs(project_path)
        os.makedirs(os.path.join(project_path, 'videos'))
        os.makedirs(os.path.join(project_path, 'data'))
        
        config = {
            'name': project_name,
            'description': project_description,
            'created_at': datetime.now().isoformat(),
            'status': 'created',
            'video_count': 0
        }
        
        ProjectService._write_json_file(os.path.join(project_path, 'config.json'), config, indent=4)
        ProjectService._invalidate_project_summary_cache(username, project_name)
            
        return config

    @staticmethod
    def update_project_metadata(username, current_name, new_name, description=""):
        existing_name = ProjectService._validate_project_name(current_name)
        updated_name = ProjectService._validate_project_name(new_name)
        updated_description = (description or '').strip()

        projects_dir = ProjectService.get_projects_dir(username)
        old_project_path = os.path.join(projects_dir, existing_name)
        new_project_path = os.path.join(projects_dir, updated_name)

        if not os.path.exists(old_project_path):
            raise ValueError('Project not found')

        if ProjectService.project_has_active_run(username, existing_name):
            ProjectService.log_operational_event(
                'project_rename_blocked_active_run',
                user_storage_key=username,
                project=existing_name,
                requested_project_name=updated_name,
            )
            raise ValueError('Stop the active workflow job before renaming this project')

        if existing_name != updated_name and os.path.exists(new_project_path):
            raise ValueError('Project already exists')

        if existing_name != updated_name:
            os.rename(old_project_path, new_project_path)

        config_path = os.path.join(new_project_path, 'config.json')
        config = ProjectService._read_json_file(config_path)

        config['name'] = updated_name
        config['description'] = updated_description
        config.setdefault('status', 'created')
        config.setdefault('video_count', 0)
        config.setdefault('created_at', datetime.now().isoformat())
        config['last_update'] = datetime.now().isoformat()

        ProjectService._write_json_file(config_path, config, indent=4)
        if existing_name != updated_name:
            ProjectService._invalidate_project_summary_cache(username, existing_name)
        ProjectService._invalidate_project_summary_cache(username, updated_name)
        ProjectService.log_operational_event(
            'project_metadata_updated',
            user_storage_key=username,
            project=updated_name,
            previous_project_name=existing_name,
            renamed=existing_name != updated_name,
        )

        return config

    @staticmethod
    def delete_project(username, name):
        """Delete a project and all its data."""
        import stat

        project_path = ProjectService.get_project_path(username, name)

        if not os.path.exists(project_path):
            raise ValueError("Project does not exist")

        if ProjectService.project_has_active_run(username, name):
            ProjectService.log_operational_event(
                'project_delete_blocked_active_run',
                user_storage_key=username,
                project=name,
            )
            raise ValueError('Stop the active workflow job before deleting this project')

        def handle_remove_readonly(func, path, exc):
            """Handle read-only files on Windows/POSIX."""
            excvalue = exc[1]
            try:
                mode = os.stat(path).st_mode
                os.chmod(path, mode | stat.S_IRWXU)
                func(path)
            except OSError:
                raise excvalue

        shutil.rmtree(project_path, onerror=handle_remove_readonly)

        ProjectService.log_operational_event(
            'project_deleted',
            user_storage_key=username,
            project=name,
        )
        ProjectService._invalidate_project_summary_cache(username, name)
        return True

    @staticmethod
    def get_project(username, name):
        try:
            project_path = ProjectService.get_project_path(username, name)
        except ValueError:
            return None
        config_path = os.path.join(project_path, 'config.json')

        if not os.path.exists(project_path):
            return None

        config = ProjectService._read_json_file(config_path, default={})
        return ProjectService._normalize_project_config(name, config, project_path)

    @staticmethod
    def save_project_config(username, name, config):
        project_path = ProjectService.get_project_path(username, name)
        config_path = os.path.join(project_path, 'config.json')

        normalized = ProjectService._normalize_project_config(name, config, project_path)
        ProjectService._write_json_file(config_path, normalized, indent=4)
        ProjectService._invalidate_project_summary_cache(username, name)

    @staticmethod
    def append_log(username, project_name, message):
        project_path = ProjectService.get_project_path(username, project_name)
        log_path = os.path.join(project_path, 'logs.txt')

        timestamp = datetime.now().strftime("[%Y-%m-%d %H:%M:%S]")
        log_entry = f"{timestamp} {message}\n"

        existing = ''
        if os.path.exists(log_path):
            with open(log_path, 'r', encoding='utf-8', errors='replace') as f:
                existing = f.read()
        ProjectService._atomic_write_text(log_path, existing + log_entry)

    @staticmethod
    def get_logs(username, project_name):
        project_path = ProjectService.get_project_path(username, project_name)
        log_path = os.path.join(project_path, 'logs.txt')

        if not os.path.exists(log_path):
            return []

        with open(log_path, 'r', encoding='utf-8', errors='replace') as f:
            return f.readlines()

    @staticmethod
    def get_log_excerpt(username, project_name, max_lines=250):
        project_path = ProjectService.get_project_path(username, project_name)
        log_path = os.path.join(project_path, 'logs.txt')
        limit = max(1, int(max_lines or 1))

        excerpt = {
            'lines': [],
            'total_lines': 0,
            'shown_lines': 0,
            'omitted_lines': 0,
            'is_truncated': False,
        }

        if not os.path.exists(log_path):
            return excerpt

        tail_lines = deque(maxlen=limit)
        with open(log_path, 'r') as log_file:
            for line in log_file:
                excerpt['total_lines'] += 1
                tail_lines.append(line)

        excerpt['lines'] = list(tail_lines)
        excerpt['shown_lines'] = len(excerpt['lines'])
        excerpt['omitted_lines'] = max(0, excerpt['total_lines'] - excerpt['shown_lines'])
        excerpt['is_truncated'] = excerpt['omitted_lines'] > 0
        return excerpt

    @staticmethod
    def _workflow_state_path(username, project_name):
        return os.path.join(ProjectService.get_project_path(username, project_name), 'workflow_state.json')

    @staticmethod
    def load_workflow_state(username, project_name):
        path = ProjectService._workflow_state_path(username, project_name)
        default_state = {
            'current_step': None,
            'active_run': None,
            'run_history': [],
            'workflow_summary': ProjectService._default_workflow_summary(),
            'step_attempts': {},
            'step_started_at': {},
            'step_finished_at': {},
            'step_statuses': {},
            'step_errors': {},
            'step_error_details': {},
            'pending_interventions': [],
            'intervention_history': [],
            'updated_at': datetime.now().isoformat()
        }

        if not os.path.exists(path):
            return default_state

        try:
            data = ProjectService._read_json_file(path, default_state)
            for key, value in default_state.items():
                data.setdefault(key, value)
            data['workflow_summary'] = ProjectService._normalize_workflow_summary(data.get('workflow_summary'))
            return data
        except Exception:
            return default_state

    @staticmethod
    def save_workflow_state(username, project_name, state):
        state = ProjectService._compact_workflow_run_history(state)
        state['updated_at'] = datetime.now().isoformat()
        path = ProjectService._workflow_state_path(username, project_name)
        ProjectService._write_json_file(path, state, indent=2)
        ProjectService._invalidate_project_summary_cache(username, project_name)

    @staticmethod
    def sync_active_run_with_queue(username, project_name, state=None):
        workflow_state = state or ProjectService.load_workflow_state(username, project_name)
        active_run = workflow_state.get('active_run') or {}
        job_id = active_run.get('job_id')
        step_name = active_run.get('step')

        if not job_id or not step_name:
            return workflow_state

        connection = None
        try:
            connection = create_redis_connection(current_app.config['REDIS_URL'])
            job = Job.fetch(job_id, connection=connection)
            job_status = ProjectService._normalize_workflow_status(job.get_status(refresh=True))
        except NoSuchJobError:
            return workflow_state
        except Exception:
            return workflow_state
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass

        if job_status == 'started':
            job_status = 'running'

        current_status = ProjectService._normalize_workflow_status(active_run.get('status'))
        if job_status == current_status:
            return workflow_state

        if job_status in {'queued', 'running'}:
            with ProjectService._workflow_lock(username, project_name):
                active_run['status'] = job_status
                if job_status == 'running' and not active_run.get('started_at'):
                    active_run['started_at'] = datetime.now().isoformat()
                workflow_state['step_statuses'][step_name] = job_status
                if job_status == 'running' and not workflow_state.get('step_started_at', {}).get(step_name):
                    workflow_state.setdefault('step_started_at', {})[step_name] = active_run.get('started_at')

                run_record = ProjectService._find_run_record(workflow_state, step_name=step_name, job_id=job_id)
                if run_record:
                    run_record['status'] = job_status
                    if job_status == 'running' and not run_record.get('started_at'):
                        run_record['started_at'] = active_run.get('started_at')

                ProjectService.save_workflow_state(username, project_name, workflow_state)
        elif job_status in {'failed', 'stopped', 'canceled'}:
            if job_status in {'stopped', 'canceled'}:
                workflow_state = ProjectService.cancel_workflow_run(
                    username, project_name, step_name, reason='Queue job stopped.', job_id=job_id
                )
            else:
                message = 'ERROR: Background worker job failed unexpectedly.'
                workflow_state = ProjectService.finish_workflow_run(
                    username,
                    project_name,
                    step_name,
                    'failed',
                    errors=[message],
                    error_details=[{
                        'message': message,
                        'category': 'hard_failure',
                        'next_action': 'Inspect worker logs and retry the step.',
                    }],
                    job_id=job_id,
                )

        return workflow_state

    @staticmethod
    def inspect_active_run_queue_state(username, project_name, state=None):
        workflow_state = state or ProjectService.load_workflow_state(username, project_name)
        active_run = workflow_state.get('active_run') or {}
        job_id = active_run.get('job_id')
        step_name = active_run.get('step')
        active_status = ProjectService._normalize_workflow_status(active_run.get('status'))

        result = {
            'state': workflow_state,
            'active_run': active_run,
            'job_id': job_id,
            'step_name': step_name,
            'active_status': active_status,
            'job_status': None,
            'job_exists': False,
            'is_live': False,
            'queue_state': 'idle',
        }

        if not job_id or not step_name:
            return result

        connection = None
        try:
            connection = create_redis_connection(current_app.config['REDIS_URL'])
            job = Job.fetch(job_id, connection=connection)
            job_status = ProjectService._normalize_workflow_status(job.get_status(refresh=True))
            if job_status == 'started':
                job_status = 'running'
            result['job_status'] = job_status
            result['job_exists'] = True
            result['is_live'] = job_status in ACTIVE_QUEUE_JOB_STATUSES
        except NoSuchJobError:
            result['job_status'] = 'missing'
        except Exception:
            result['job_status'] = 'unknown'
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass

        live_statuses = {'queued', 'deferred', 'scheduled', 'running'}
        if result['job_exists'] and result['job_status'] in {'queued', 'deferred', 'scheduled'}:
            result['queue_state'] = 'healthy_queued'
        elif result['job_exists'] and result['job_status'] == 'running':
            result['queue_state'] = 'healthy_running'
        elif result['job_status'] == 'missing' and active_status in {'queued', 'running'}:
            result['queue_state'] = 'blocked_missing_queue_record'
        elif result['job_status'] == 'unknown' and active_status in {'queued', 'running'}:
            result['queue_state'] = 'queue_state_unknown'
        elif active_status in {'queued', 'running'} and result['job_status'] not in live_statuses:
            result['queue_state'] = 'stale_active_run'

        return result

    @staticmethod
    def project_has_active_run(username, project_name, state=None):
        workflow_state = ProjectService.sync_active_run_with_queue(
            username,
            project_name,
            state=state or ProjectService.load_workflow_state(username, project_name),
        )
        active_run = workflow_state.get('active_run') or {}
        return ProjectService._normalize_workflow_status(active_run.get('status')) in ('queued', 'running')

    @staticmethod
    def record_admin_workflow_action(username, project_name, action, admin_email, step_name=None, job_id=None, note=None):
        ProjectService.append_intervention_history(username, project_name, {
            'timestamp': datetime.now().isoformat(),
            'action': action,
            'step': step_name,
            'job_id': job_id,
            'admin_email': admin_email,
            'note': note,
            'source': 'admin',
        })
        ProjectService.log_operational_event(
            action,
            user_storage_key=username,
            project=project_name,
            step=step_name,
            job_id=job_id,
            admin_email=admin_email,
            note=note,
        )
        monitoring.add_breadcrumb(
            category='admin.workflow',
            message=action,
            level='info',
            data={
                'project': project_name,
                'step': step_name,
                'job_id': job_id,
                'user_storage_key': username,
                'admin_email': admin_email,
            },
        )

    @staticmethod
    def _user_safe_workflow_message(status, detail=None):
        normalized_status = ProjectService._normalize_workflow_status(status)
        detail = detail if isinstance(detail, dict) else {}

        if normalized_status == 'failed':
            return 'Analysis failed. Please try again or contact the administrator.'
        if normalized_status == 'cancelled':
            return 'Analysis cancelled.'
        if normalized_status == 'pending':
            return detail.get('message') or 'Ready to run.'
        return detail.get('message')

    @staticmethod
    def serialize_workflow_state_for_user(state):
        step_statuses = state.get('step_statuses', {}) or {}
        raw_details = state.get('step_error_details', {}) or {}
        safe_details = {}

        for step_name, details in raw_details.items():
            detail = (details or [{}])[0] or {}
            message = ProjectService._user_safe_workflow_message(step_statuses.get(step_name), detail)
            safe_details[step_name] = [{'message': message}] if message else []

        run_history = []
        for run in state.get('run_history', []) or []:
            run_history.append({
                'run_id': run.get('run_id'),
                'job_id': run.get('job_id'),
                'step': run.get('step'),
                'attempt': run.get('attempt'),
                'status': ProjectService._normalize_workflow_status(run.get('status')),
                'queued_at': run.get('queued_at'),
                'started_at': run.get('started_at'),
                'finished_at': run.get('finished_at'),
            })

        active_run = state.get('active_run') or None
        if active_run:
            active_run = {
                'run_id': active_run.get('run_id'),
                'job_id': active_run.get('job_id'),
                'queue_name': active_run.get('queue_name'),
                'worker_name': active_run.get('worker_name'),
                'step': active_run.get('step'),
                'attempt': active_run.get('attempt'),
                'status': ProjectService._normalize_workflow_status(active_run.get('status')),
                'queued_at': active_run.get('queued_at'),
                'started_at': active_run.get('started_at'),
                'finished_at': active_run.get('finished_at'),
            }

        return {
            'current_step': state.get('current_step'),
            'active_run': active_run,
            'run_history': run_history,
            'pending_interventions': state.get('pending_interventions', []),
            'step_statuses': step_statuses,
            'step_attempts': state.get('step_attempts', {}),
            'step_errors': {},
            'step_error_details': safe_details,
            'updated_at': state.get('updated_at'),
        }

    @staticmethod
    def _normalize_workflow_status(status):
        aliases = {
            'complete': 'completed',
            'error': 'failed',
        }
        return aliases.get(status, status)

    @staticmethod
    def _find_run_record(state, step_name=None, job_id=None):
        run_history = list(reversed(state.get('run_history', [])))
        if job_id:
            for run_record in run_history:
                if run_record.get('job_id') == job_id:
                    return run_record
            return None
        for run_record in run_history:
            if step_name and run_record.get('step') == step_name and run_record.get('finished_at') is None:
                return run_record
        return None

    @staticmethod
    def enqueue_workflow_run(username, project_name, step_name, job_id, queue_name):
        with ProjectService._workflow_lock(username, project_name):
            state = ProjectService.load_workflow_state(username, project_name)
            active_run = state.get('active_run') or {}
            active_status = ProjectService._normalize_workflow_status(active_run.get('status'))

            if active_run and active_status in ('queued', 'running'):
                ProjectService.log_operational_event(
                    'workflow_enqueue_blocked_active_run',
                    user_storage_key=username,
                    project=project_name,
                    step=step_name,
                    active_step=active_run.get('step'),
                    active_job_id=active_run.get('job_id'),
                    active_status=active_status,
                )
                return {'started': False, 'active_run': active_run, 'state': state}

            queued_at = datetime.now().isoformat()
            attempt_number = int(state.get('step_attempts', {}).get(step_name, 0)) + 1
            run_record = {
                'run_id': job_id,
                'job_id': job_id,
                'queue_name': queue_name,
                'worker_name': None,
                'step': step_name,
                'attempt': attempt_number,
                'status': 'queued',
                'queued_at': queued_at,
                'started_at': None,
                'finished_at': None,
                'error_category': None,
                'errors': [],
                'error_details': []
            }

            state['current_step'] = step_name
            state['active_run'] = {
                'run_id': job_id,
                'job_id': job_id,
                'queue_name': queue_name,
                'worker_name': None,
                'step': step_name,
                'attempt': attempt_number,
                'status': 'queued',
                'queued_at': queued_at,
                'started_at': None,
                'finished_at': None
            }
            state['step_attempts'][step_name] = attempt_number
            state['step_statuses'][step_name] = 'queued'
            state['step_errors'][step_name] = []
            state['step_error_details'][step_name] = []
            state['pending_interventions'] = [
                item for item in state.get('pending_interventions', []) if item.get('step') != step_name
            ]
            state['run_history'].append(run_record)
            ProjectService.save_workflow_state(username, project_name, state)
        ProjectService.log_operational_event(
            'workflow_queued',
            user_storage_key=username,
            project=project_name,
            step=step_name,
            job_id=job_id,
            queue_name=queue_name,
            attempt=attempt_number,
        )
        return {'started': True, 'active_run': state['active_run'], 'state': state}

    @staticmethod
    def mark_workflow_run_started(username, project_name, step_name, job_id=None, worker_name=None):
        with ProjectService._workflow_lock(username, project_name):
            state = ProjectService.load_workflow_state(username, project_name)
            run_record = ProjectService._find_run_record(state, step_name=step_name, job_id=job_id)
            if run_record and run_record.get('status') == 'cancelled':
                return None

            started_at = datetime.now().isoformat()
            active_run = state.get('active_run') or {}

            if active_run and active_run.get('step') == step_name and (not job_id or active_run.get('job_id') == job_id):
                active_run['status'] = 'running'
                active_run['started_at'] = started_at
                active_run['worker_name'] = worker_name

            if run_record:
                run_record['status'] = 'running'
                run_record['started_at'] = started_at
                run_record['worker_name'] = worker_name

            state['current_step'] = step_name
            state['step_statuses'][step_name] = 'running'
            state['step_started_at'][step_name] = started_at
            ProjectService.save_workflow_state(username, project_name, state)
        ProjectService.log_operational_event(
            'workflow_started',
            user_storage_key=username,
            project=project_name,
            step=step_name,
            job_id=job_id or active_run.get('job_id'),
            worker_name=worker_name,
            attempt=(run_record or active_run or {}).get('attempt'),
        )
        return state

    @staticmethod
    def cancel_workflow_run(username, project_name, step_name, reason, job_id=None):
        with ProjectService._workflow_lock(username, project_name):
            state = ProjectService.load_workflow_state(username, project_name)
            finished_at = datetime.now().isoformat()
            cancellation_message = f'Cancelled: {reason}' if reason else 'Cancelled by user.'
            cancellation_detail = {
                'message': cancellation_message,
                'category': 'cancelled',
                'next_action': 'Restart the workflow step when ready.'
            }

            state['current_step'] = step_name
            state['step_statuses'][step_name] = 'cancelled'
            state['step_errors'][step_name] = [cancellation_message]
            state['step_error_details'][step_name] = [cancellation_detail]
            state['step_finished_at'][step_name] = finished_at
            state['pending_interventions'] = [
                item for item in state.get('pending_interventions', []) if item.get('step') != step_name
            ]

            active_run = state.get('active_run')
            active_matches = (
                active_run is None
                or (active_run.get('step') == step_name and (not job_id or active_run.get('job_id') == job_id))
            )
            if active_run and active_matches:
                active_run['status'] = 'cancelled'
                active_run['finished_at'] = finished_at

            run_record = ProjectService._find_run_record(state, step_name=step_name, job_id=job_id)
            if run_record:
                run_record['status'] = 'cancelled'
                run_record['finished_at'] = finished_at
                run_record['errors'] = [cancellation_message]
                run_record['error_details'] = [cancellation_detail]
                run_record['error_category'] = 'cancelled'

            if active_matches:
                state['active_run'] = None
            ProjectService.save_workflow_state(username, project_name, state)
        ProjectService.log_operational_event(
            'workflow_cancelled',
            user_storage_key=username,
            project=project_name,
            step=step_name,
            job_id=job_id or (run_record or active_run or {}).get('job_id'),
            attempt=(run_record or active_run or {}).get('attempt'),
            reason=reason,
            duration_seconds=ProjectService._calculate_duration_seconds(
                (run_record or active_run or {}).get('started_at'),
                finished_at,
            ),
        )
        return state

    @staticmethod
    def start_workflow_run(username, project_name, step_name):
        state = ProjectService.load_workflow_state(username, project_name)
        active_run = state.get('active_run')

        if active_run and ProjectService._normalize_workflow_status(active_run.get('status')) in ('queued', 'running'):
            return {'started': False, 'active_run': active_run, 'state': state}

        started_at = datetime.now().isoformat()
        attempt_number = int(state.get('step_attempts', {}).get(step_name, 0)) + 1
        run_id = f'{step_name}-{attempt_number}-{started_at}'
        run_record = {
            'run_id': run_id,
            'step': step_name,
            'attempt': attempt_number,
            'status': 'running',
            'started_at': started_at,
            'finished_at': None,
            'error_category': None,
            'errors': [],
            'error_details': []
        }

        state['current_step'] = step_name
        state['active_run'] = {
            'run_id': run_id,
            'step': step_name,
            'attempt': attempt_number,
            'status': 'running',
            'started_at': started_at
        }
        state['step_attempts'][step_name] = attempt_number
        state['step_started_at'][step_name] = started_at
        state['step_statuses'][step_name] = 'running'
        state['step_errors'][step_name] = []
        state['step_error_details'][step_name] = []
        state['run_history'].append(run_record)
        ProjectService.save_workflow_state(username, project_name, state)
        return {'started': True, 'active_run': state['active_run'], 'state': state}

    @staticmethod
    def finish_workflow_run(username, project_name, step_name, status, errors=None, error_details=None, job_id=None):
        with ProjectService._workflow_lock(username, project_name):
            state = ProjectService.load_workflow_state(username, project_name)
            finished_at = datetime.now().isoformat()
            status = ProjectService._normalize_workflow_status(status)
            errors = errors or []
            error_details = error_details or []
            run_record = ProjectService._find_run_record(state, step_name=step_name, job_id=job_id)

            active_run = state.get('active_run')
            active_matches = (
                active_run is None
                or (active_run.get('step') == step_name and (not job_id or active_run.get('job_id') == job_id))
            )

            if run_record and run_record.get('status') == 'cancelled':
                if active_run and active_matches:
                    state['active_run'] = None
                    ProjectService.save_workflow_state(username, project_name, state)
                return state

            state['current_step'] = step_name
            state['step_statuses'][step_name] = status
            state['step_errors'][step_name] = errors
            state['step_error_details'][step_name] = error_details
            state['step_finished_at'][step_name] = finished_at

            if active_run and active_matches:
                active_run['status'] = status
                active_run['finished_at'] = finished_at

            if run_record:
                run_record['status'] = status
                run_record['finished_at'] = finished_at
                run_record['errors'] = errors
                run_record['error_details'] = error_details
                run_record['error_category'] = error_details[0].get('category') if error_details else None

            if active_matches:
                state['active_run'] = None
            ProjectService.save_workflow_state(username, project_name, state)
        ProjectService.log_operational_event(
            'workflow_finished',
            level='warning' if status == 'failed' else 'info',
            user_storage_key=username,
            project=project_name,
            step=step_name,
            job_id=job_id or (run_record or active_run or {}).get('job_id'),
            attempt=(run_record or active_run or {}).get('attempt'),
            status=status,
            error_category=error_details[0].get('category') if error_details else None,
            error_count=len(errors),
            duration_seconds=ProjectService._calculate_duration_seconds(
                (run_record or active_run or {}).get('started_at') or state.get('step_started_at', {}).get(step_name),
                finished_at,
            ),
        )
        if status == 'failed':
            monitoring.capture_message_with_context(
                'Workflow step failed',
                level='error',
                tags={
                    'project': project_name,
                    'step': step_name,
                    'job_id': job_id or (run_record or active_run or {}).get('job_id'),
                    'user_storage_key': username,
                },
                contexts={
                    'workflow': {
                        'project': project_name,
                        'step': step_name,
                        'job_id': job_id or (run_record or active_run or {}).get('job_id'),
                        'status': status,
                        'error_category': error_details[0].get('category') if error_details else None,
                    }
                },
                extras={
                    'errors': errors,
                    'error_details': error_details,
                },
            )
        return state

    @staticmethod
    def set_workflow_step_state(username, project_name, step_name, status, errors=None):
        state = ProjectService.load_workflow_state(username, project_name)
        state['current_step'] = step_name
        state['step_statuses'][step_name] = ProjectService._normalize_workflow_status(status)
        state['step_errors'][step_name] = errors or []
        ProjectService.save_workflow_state(username, project_name, state)

    @staticmethod
    def set_pending_interventions(username, project_name, interventions):
        state = ProjectService.load_workflow_state(username, project_name)
        pending_interventions = []
        for intervention in interventions:
            step_name = intervention.get('step')
            pending_interventions.append({
                **intervention,
                'status': intervention.get('status', 'waiting'),
                'created_at': intervention.get('created_at', datetime.now().isoformat()),
                'attempt_number': state.get('step_attempts', {}).get(step_name, 1)
            })
            if step_name:
                state['current_step'] = step_name
                state['step_statuses'][step_name] = 'waiting_for_intervention'

        state['pending_interventions'] = pending_interventions
        ProjectService.save_workflow_state(username, project_name, state)

    @staticmethod
    def append_intervention_history(username, project_name, record):
        state = ProjectService.load_workflow_state(username, project_name)
        state['intervention_history'].append(record)
        ProjectService.save_workflow_state(username, project_name, state)

    @staticmethod
    def update_last_step(username, project_name, step_name):
        project = ProjectService.get_project(username, project_name)
        if project:
            project['last_step'] = step_name
            project['last_update'] = datetime.now().isoformat()
            ProjectService.save_project_config(username, project_name, project)

    @staticmethod
    def save_patient_selection(username, project_name, manifest):
        """Save patient selection manifest to project directory.

        Args:
            username: Username
            project_name: Project name
            manifest: Patient selection manifest dict with project_patient_id and video_patients
        """
        manifest_path = os.path.join(ProjectService.get_project_path(username, project_name), 'patient_selection.json')
        normalized_manifest = ProjectService._normalize_patient_selection_manifest(manifest)
        ProjectService._write_json_file(manifest_path, normalized_manifest, indent=2)
        ProjectService._invalidate_project_summary_cache(username, project_name)

    @staticmethod
    def clear_results_file(username, project_name):
        results_path = ProjectService.get_results_file_path(username, project_name)
        if os.path.exists(results_path):
            os.remove(results_path)
            ProjectService._invalidate_project_summary_cache(username, project_name)

    @staticmethod
    def remove_video_from_results(username, project_name, video_name):
        results_validation = ProjectService.validate_results_file(username, project_name)
        if not results_validation.get('valid'):
            return False

        normalized_columns = results_validation.get('normalized_columns') or {}
        video_column = normalized_columns.get('video_name') or normalized_columns.get('video')
        if not video_column:
            return False

        target_video_name = os.path.splitext(video_name or '')[0]

        try:
            import pandas as pd

            df = pd.read_csv(results_validation['path'])
            if video_column not in df.columns:
                return False

            keep_mask = df[video_column].astype(str).map(
                lambda value: os.path.splitext(value.strip())[0] != target_video_name
            )
            if bool(keep_mask.all()):
                return False

            remaining = df[keep_mask]
            if remaining.empty:
                ProjectService.clear_results_file(username, project_name)
            else:
                ProjectService._atomic_write_text(results_validation['path'], remaining.to_csv(index=False))
                ProjectService._invalidate_project_summary_cache(username, project_name)
            return True
        except Exception:
            return False

    @staticmethod
    def prune_video_from_workflow_state(username, project_name, video_name):
        if not video_name:
            return

        state = ProjectService.load_workflow_state(username, project_name)
        state['pending_interventions'] = [
            item for item in state.get('pending_interventions', [])
            if item.get('video_name') != video_name
        ]
        state['intervention_history'] = [
            item for item in state.get('intervention_history', [])
            if item.get('video_name') != video_name
        ]
        ProjectService.save_workflow_state(username, project_name, state)

    @staticmethod
    def handle_deleted_video(username, project_name, video_name):
        changed = False

        if ProjectService.reset_patient_selection(username, project_name, video_name=video_name):
            changed = True

        if ProjectService.remove_video_from_results(username, project_name, video_name):
            changed = True

        ProjectService.prune_video_from_workflow_state(username, project_name, video_name)
        return changed

    @staticmethod
    def invalidate_workflow_steps(username, project_name, step_names, reason=None):
        state = ProjectService.load_workflow_state(username, project_name)
        normalized_steps = [step_name for step_name in step_names if step_name]
        if not normalized_steps:
            return state

        detail = None
        if reason:
            detail = {
                'message': reason,
                'category': 'stale_output',
                'next_action': 'Rerun this step to refresh results.'
            }

        state['pending_interventions'] = [
            item for item in state.get('pending_interventions', []) if item.get('step') not in normalized_steps
        ]

        active_run = state.get('active_run') or {}
        if active_run.get('step') in normalized_steps:
            state['active_run'] = None

        for step_name in normalized_steps:
            state['current_step'] = step_name
            state['step_statuses'][step_name] = 'pending'
            state['step_errors'][step_name] = []
            state['step_error_details'][step_name] = [detail] if detail else []
            state.get('step_finished_at', {}).pop(step_name, None)

            for run_record in reversed(state.get('run_history', [])):
                if run_record.get('step') == step_name and run_record.get('finished_at') is None:
                    run_record['status'] = 'cancelled'
                    run_record['finished_at'] = datetime.now().isoformat()
                    run_record['errors'] = [reason] if reason else []
                    run_record['error_details'] = [detail] if detail else []
                    run_record['error_category'] = detail.get('category') if detail else None
                    break

        ProjectService.save_workflow_state(username, project_name, state)
        return state

    @staticmethod
    def set_patient_selection(username, project_name, person_id, video_name=None):
        manifest = ProjectService._normalize_patient_selection_manifest(
            ProjectService.load_patient_selection(username, project_name)
        )
        timestamp = datetime.now().isoformat()
        safe_video_name = os.path.splitext(video_name)[0] if video_name else None

        if safe_video_name:
            manifest['video_patients'][safe_video_name] = {
                'selected_id': int(person_id),
                'updated_at': timestamp
            }
        else:
            manifest['project_patient_id'] = int(person_id)

        manifest['last_updated'] = timestamp
        ProjectService.save_patient_selection(username, project_name, manifest)
        return manifest

    @staticmethod
    def reset_patient_selection(username, project_name, video_name=None):
        manifest_path = os.path.join(ProjectService.get_project_path(username, project_name), 'patient_selection.json')
        if not os.path.exists(manifest_path):
            return False

        if video_name:
            safe_video_name = os.path.splitext(video_name)[0]
            manifest = ProjectService._normalize_patient_selection_manifest(
                ProjectService.load_patient_selection(username, project_name)
            )
            if safe_video_name not in manifest['video_patients']:
                return False

            del manifest['video_patients'][safe_video_name]
            manifest['last_updated'] = datetime.now().isoformat()
            if manifest['video_patients'] or manifest.get('project_patient_id'):
                ProjectService.save_patient_selection(username, project_name, manifest)
            else:
                os.remove(manifest_path)
                ProjectService._invalidate_project_summary_cache(username, project_name)
            return True

        os.remove(manifest_path)
        ProjectService._invalidate_project_summary_cache(username, project_name)
        return True

    @staticmethod
    def mark_patient_selection_updated(username, project_name):
        project = ProjectService.get_project(username, project_name)
        if not project:
            return

        project['last_step'] = 'patient_selection'
        project['last_update'] = datetime.now().isoformat()
        project['status'] = 'patient selection updated'
        ProjectService.save_project_config(username, project_name, project)
        ProjectService.clear_results_file(username, project_name)
        ProjectService.invalidate_workflow_steps(
            username,
            project_name,
            ['dystonia'],
            reason='Patient selection changed after the last dystonia analysis.'
        )

    @staticmethod
    def mark_videos_uploaded(username, project_name):
        project = ProjectService.get_project(username, project_name)
        if not project:
            return

        workflow_state = ProjectService.load_workflow_state(username, project_name)
        results_validation = ProjectService.validate_results_file(username, project_name)
        step_statuses = workflow_state.get('step_statuses') or {}
        prior_analysis_exists = bool(results_validation.get('valid')) or bool(workflow_state.get('run_history'))
        if not prior_analysis_exists:
            prior_analysis_exists = project.get('last_step') in {
                'rotation', 'keypoints', 'tracking', 'smoothing', 'dystonia', 'patient_selection'
            }
        if not prior_analysis_exists:
            prior_analysis_exists = any(
                status in {'queued', 'running', 'waiting_for_intervention', 'failed', 'error', 'cancelled', 'completed'}
                for status in step_statuses.values()
            )

        project['last_step'] = 'upload'
        project['last_update'] = datetime.now().isoformat()
        project['status'] = 'videos uploaded'
        ProjectService.save_project_config(username, project_name, project)
        ProjectService.clear_results_file(username, project_name)
        ProjectService.log_operational_event(
            'videos_uploaded',
            user_storage_key=username,
            project=project_name,
            video_count=project.get('video_count'),
            prior_analysis_exists=prior_analysis_exists,
        )
        if prior_analysis_exists:
            ProjectService.invalidate_workflow_steps(
                username,
                project_name,
                ['rotation', 'keypoints', 'tracking', 'smoothing', 'dystonia'],
                reason='New videos were added after the last analysis. Rerun the automated workflow to process them.'
            )
            ProjectService.log_operational_event(
                'workflow_invalidated_after_upload',
                user_storage_key=username,
                project=project_name,
                invalidated_steps=['rotation', 'keypoints', 'tracking', 'smoothing', 'dystonia'],
            )

    @staticmethod
    def load_patient_selection(username, project_name):
        """Load patient selection manifest from project directory.

        Args:
            username: Username
            project_name: Project name

        Returns:
            Patient selection manifest dict or None if not exists
        """
        manifest_path = os.path.join(ProjectService.get_project_path(username, project_name), 'patient_selection.json')

        if not os.path.exists(manifest_path):
            return None

        try:
            manifest = ProjectService._read_json_file(manifest_path, default=None)
            if manifest is None:
                return None
            return ProjectService._normalize_patient_selection_manifest(manifest)
        except Exception:
            return None

    @staticmethod
    def _build_project_state_summary_uncached(username, project_name, project=None):
        project_data = project or ProjectService.get_project(username, project_name)
        if not project_data:
            return None

        workflow_state = ProjectService.sync_active_run_with_queue(
            username,
            project_name,
            state=ProjectService.load_workflow_state(username, project_name),
        )
        patient_selection = ProjectService.load_patient_selection(username, project_name)
        results_validation = ProjectService.validate_results_file(username, project_name)

        active_run = workflow_state.get('active_run') or {}
        step_statuses = workflow_state.get('step_statuses') or {}
        pending_interventions = workflow_state.get('pending_interventions') or []
        last_step = project_data.get('last_step')
        has_videos = project_data.get('video_count', 0) > 0
        has_valid_results = bool(results_validation.get('valid'))

        status_key = 'created'
        status_label = 'Created'
        status_variant = 'secondary'

        if not has_videos:
            status_key = 'created'
            status_label = 'Created'
        elif has_valid_results:
            status_key = 'results_ready'
            status_label = 'Results ready'
            status_variant = 'success'
        elif pending_interventions or any(status == 'waiting_for_intervention' for status in step_statuses.values()):
            status_key = 'needs_intervention'
            status_label = 'Needs intervention'
            status_variant = 'warning'
        elif active_run.get('status') in ('queued', 'running'):
            running_step = (active_run.get('step') or 'analysis').replace('_', ' ')
            status_key = 'running'
            active_status = 'queued' if active_run.get('status') == 'queued' else 'running'
            status_label = f'{running_step.title()} {active_status}'
            status_variant = 'info'
        elif last_step == 'patient_selection':
            status_key = 'patient_selection_updated'
            status_label = 'Patient selection updated'
            status_variant = 'warning'
        elif any(status in ('error', 'failed') for status in step_statuses.values()):
            status_key = 'analysis_failed'
            status_label = 'Analysis failed'
            status_variant = 'danger'
        elif any(status == 'cancelled' for status in step_statuses.values()):
            status_key = 'analysis_cancelled'
            status_label = 'Analysis cancelled'
            status_variant = 'warning'
        elif last_step:
            labels = {
                'upload': 'Videos uploaded',
                'rotation': 'Rotation complete',
                'keypoints': 'Keypoints complete',
                'tracking': 'Tracking complete',
                'smoothing': 'Smoothing complete',
                'dystonia': 'Analysis complete'
            }
            status_key = last_step
            status_label = labels.get(last_step, 'In progress')
            status_variant = 'primary'
        else:
            status_key = 'videos_uploaded'
            status_label = 'Videos uploaded'
            status_variant = 'primary'

        summary = dict(project_data)
        summary.update({
            'workflow_state': workflow_state,
            'patient_selection': patient_selection,
            'results_validation': results_validation,
            'has_videos': has_videos,
            'has_valid_results': has_valid_results,
            'status_key': status_key,
            'status_label': status_label,
            'status_variant': status_variant
        })
        summary['status'] = status_label.lower()
        return summary

    @staticmethod
    def get_project_state_summary(username, project_name, project=None):
        if project is not None:
            return ProjectService._build_project_state_summary_uncached(username, project_name, project=project)

        cache = ProjectService._summary_cache_store()
        cache_key = ProjectService._summary_cache_key(username, project_name)
        fingerprint = ProjectService._project_summary_fingerprint(username, project_name)
        cached_entry = cache.get(cache_key)
        if cached_entry and cached_entry.get('fingerprint') == fingerprint:
            return copy.deepcopy(cached_entry.get('summary'))

        summary = ProjectService._build_project_state_summary_uncached(username, project_name)
        if summary is None:
            cache.pop(cache_key, None)
            return None

        cache[cache_key] = {
            'fingerprint': fingerprint,
            'summary': copy.deepcopy(summary),
        }
        return summary

    @staticmethod
    def get_project_open_target(username, project_name, project=None):
        summary = ProjectService.get_project_state_summary(username, project_name, project=project)
        if not summary:
            return None

        if not summary.get('has_videos'):
            return 'main.project_manage'
        if summary.get('has_valid_results'):
            return 'main.project_results'
        return 'main.project_workflow'

    @staticmethod
    def list_project_summaries(username):
        projects_dir = ProjectService.get_projects_dir(username)
        if not os.path.exists(projects_dir):
            return []

        summaries = []
        for name in os.listdir(projects_dir):
            path = os.path.join(projects_dir, name)
            if not os.path.isdir(path):
                continue

            summary = ProjectService.get_project_state_summary(username, name)
            if summary:
                summaries.append(summary)
        return summaries

    @staticmethod
    def get_project_artifact_summary(username, project_name):
        project_path = ProjectService.get_project_path(username, project_name)
        videos_dir = os.path.join(project_path, 'videos')
        processed_dir = os.path.join(project_path, 'processed_videos')
        logs_path = os.path.join(project_path, 'logs.txt')
        workflow_state_path = ProjectService._workflow_state_path(username, project_name)
        patient_selection_path = os.path.join(project_path, 'patient_selection.json')
        config_path = os.path.join(project_path, 'config.json')
        results_path = ProjectService.get_results_file_path(username, project_name)

        allowed_extensions = set(ProjectService.get_allowed_video_extensions(with_dot=True))

        def count_files(directory, suffixes=None):
            if not os.path.exists(directory):
                return 0
            count = 0
            for filename in os.listdir(directory):
                path = os.path.join(directory, filename)
                if not os.path.isfile(path):
                    continue
                if suffixes and os.path.splitext(filename)[1].lower() not in suffixes:
                    continue
                count += 1
            return count

        return {
            'project_path': project_path,
            'config_present': os.path.exists(config_path),
            'workflow_state_present': os.path.exists(workflow_state_path),
            'patient_selection_present': os.path.exists(patient_selection_path),
            'logs_present': os.path.exists(logs_path),
            'results_present': os.path.exists(results_path),
            'results_valid': bool(ProjectService.validate_results_file(username, project_name).get('valid')),
            'video_count': count_files(videos_dir, suffixes=allowed_extensions),
            'processed_video_count': count_files(processed_dir, suffixes=allowed_extensions),
        }

    @staticmethod
    def get_patient_override(username, project_name):
        """Get current patient override status for project.

        Args:
            username: Username
            project_name: Project name

        Returns:
            Dict with project_patient_id and video_patients, or None if no override
        """
        manifest = ProjectService.load_patient_selection(username, project_name)
        if not manifest:
            return None

        return {
            'project_patient_id': manifest.get('project_patient_id'),
            'video_patients': manifest.get('video_patients', {}),
            'last_updated': manifest.get('last_updated')
        }

    @staticmethod
    def get_next_step_info(username, project_name):
        """Determine the next step based on project state."""
        project = ProjectService.get_project(username, project_name)
        if not project:
            return None
            
        last_step = project.get('last_step')
        video_count = project.get('video_count', 0)
        
        if video_count == 0:
            return {
                'message': 'Project created. Please upload videos to begin.',
                'btn_text': 'Upload Videos',
                'endpoint': 'main.project_manage',
                'variant': 'warning'
            }

        if not last_step:
            return {
                'message': 'Videos are ready. Start the automated analysis workflow.',
                'btn_text': 'Start Analysis',
                'endpoint': 'main.project_workflow',
                'variant': 'primary'
            }
            
        steps = {
            'upload': {
                'endpoint': 'main.project_workflow',
                'msg': 'Videos uploaded. Start the automated analysis workflow.',
                'btn': 'Start Analysis'
            },
            'rotation': {
                'endpoint': 'main.project_workflow',
                'msg': 'Rotation completed. Continue in automated analysis.',
                'btn': 'Continue Analysis'
            },
            'keypoints': {
                'endpoint': 'main.project_workflow',
                'msg': 'Keypoint extraction completed. Continue in automated analysis.',
                'btn': 'Continue Analysis'
            },
            'tracking': {
                'endpoint': 'main.project_workflow',
                'msg': 'Tracking completed. Continue in automated analysis.',
                'btn': 'Continue Analysis'
            },
            'smoothing': {
                'endpoint': 'main.project_workflow',
                'msg': 'Smoothing completed. Continue in automated analysis.',
                'btn': 'Continue Analysis'
            },
            'dystonia': {
                'endpoint': 'main.project_results',
                'msg': 'Analysis complete. Review results below.',
                'btn': 'View Results'
            },
            'patient_selection': {
                'endpoint': 'main.project_results',
                'msg': 'Patient selection changed. Re-run dystonia analysis to refresh results for the updated patient.',
                'btn': 'Go to Results'
            }
        }
        
        info = steps.get(last_step)
        if not info:
            # Default to rotation if videos exist but no step recorded
             return {
                'message': 'Ready to start processing.',
                'btn_text': 'Start Workflow',
                'endpoint': 'main.project_workflow',
                'variant': 'primary'
            }
            
        return {
            'message': info['msg'],
            'btn_text': info['btn'],
            'endpoint': info['endpoint'],
            'variant': 'success' if last_step == 'dystonia' else 'primary'
        }
