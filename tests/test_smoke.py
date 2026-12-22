import csv
import io
import tempfile
import unittest
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import os

from app import create_app
from app.extensions import db
from app.models import UserSession
from app.services.auth_service import AuthService
from app.services.project_service import ProjectService


def build_test_config(base_dir, redis_required=False):
    instance_dir = base_dir / 'instance'
    return type(
        'TestConfig',
        (),
        {
            'TESTING': True,
            'SECRET_KEY': 'test-secret',
            'BASE_DIR': str(base_dir),
            'UPLOAD_FOLDER': str(base_dir / 'uploads'),
            'OUTPUT_FOLDER': str(base_dir / 'outputs'),
            'INSTANCE_FOLDER': str(instance_dir),
            'DATABASE_PATH': str(instance_dir / 'dxtonia.sqlite3'),
            'SQLALCHEMY_DATABASE_URI': f"sqlite:///{instance_dir / 'dxtonia.sqlite3'}",
            'SQLALCHEMY_TRACK_MODIFICATIONS': False,
            'REDIS_URL': 'redis://127.0.0.1:6399/15',
            'RQ_QUEUE_NAME': 'test-dxtonia',
            'RQ_JOB_TIMEOUT': 60,
            'RQ_RESULT_TTL': 60,
            'RQ_FAILURE_TTL': 60,
            'MAX_CONTENT_LENGTH': 16 * 1024 * 1024,
            'MAX_PROJECTS_PER_USER': 25,
            'MAX_TOTAL_STORAGE_BYTES_PER_USER': 1024 * 1024 * 1024,
            'MAX_UPLOAD_BYTES_PER_FILE': 16 * 1024 * 1024,
            'STORAGE_CLEANUP_MIN_AGE_HOURS': 24,
            'BACKUP_ROOT': str(base_dir / 'backups'),
            'BACKUP_RETENTION_COUNT': 7,
            'BACKUP_NAME_PREFIX': 'dxtonia-backup',
            'BACKUP_ACTIVITY_LOG_PATH': str(instance_dir / 'admin-backup-activity.json'),
            'BACKUP_SCHEDULE_ENABLED': False,
            'BACKUP_SCHEDULE_HOUR': 2,
            'BACKUP_SCHEDULE_MINUTE': 0,
            'BACKUP_SCHEDULE_LOG_PATH': str(base_dir / '.run' / 'backup-schedule.log'),
            'BACKUP_SCHEDULE_MAX_AGE_SECONDS': 36 * 60 * 60,
            'ALLOWED_VIDEO_EXTENSIONS': ('mp4', 'mov', 'avi', 'm4v'),
            'PASSWORD_MIN_LENGTH': 8,
            'ACTIVE_SESSION_IDLE_TIMEOUT_SECONDS': 30 * 60,
            'ACTIVE_USER_ACTIVITY_WINDOW_SECONDS': 24 * 60 * 60,
            'RECENT_LOGIN_WINDOW_SECONDS': 24 * 60 * 60,
            'SESSION_ACTIVITY_TOUCH_INTERVAL_SECONDS': 60,
            'PROJECT_LOG_VIEW_MAX_LINES': 250,
            'ADMIN_PROJECT_LOG_VIEW_MAX_LINES': 200,
            'HOME_PROJECTS_PAGE_SIZE_OPTIONS': (6, 9, 12, 24),
            'HOME_PROJECTS_DEFAULT_PAGE_SIZE': 6,
            'WORKFLOW_RUN_HISTORY_LIMIT': 3,
            'TRACKING_MIN_CONFIDENCE_THRESHOLD': 0.5,
            'TRACKING_MIN_VALID_KEYPOINTS': 20,
            'TRACKING_GAP_DETECTION_WINDOW': 10,
            'HOC_MODEL_DIR': str(base_dir / 'models' / 'HOCmodel'),
            'OPENPOSE_SEARCH_DIRS': (str(base_dir / 'openpose_src' / 'openpose'),),
            'EXIFTOOL_PATH': '',
            'FFMPEG_PATH': '',
            'ADMIN_EMAILS': ('admin@example.com',),
            'ADMIN_EMAIL_AUTO_GRANT': True,
            'HEALTHCHECK_REDIS_REQUIRED': redis_required,
            'SENTRY_DSN': '',
            'SENTRY_ENVIRONMENT': 'test',
            'SENTRY_TRACES_SAMPLE_RATE': 0.0,
        },
    )


class SmokeTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmpdir.name)
        self.app = create_app(build_test_config(self.base_dir))
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmpdir.cleanup()

    def register_user(self, email='user@example.com', password='Password1'):
        return self.client.post(
            '/register',
            data={
                'email': email,
                'password': password,
                'confirm_password': password,
            },
            follow_redirects=False,
        )

    def login_user(self, email='user@example.com', password='Password1', follow_redirects=False):
        return self.client.post(
            '/login',
            data={'email': email, 'password': password},
            follow_redirects=follow_redirects,
        )

    def test_health_endpoint_returns_ok(self):
        response = self.client.get('/health')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'status': 'ok'})

    def test_ready_endpoint_reports_ready_when_database_is_available(self):
        response = self.client.get('/ready')
        payload = response.get_json()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['status'], 'ready')
        self.assertTrue(payload['checks']['database']['ok'])
        self.assertFalse(payload['checks']['redis']['required'])

    def test_ready_endpoint_requires_redis_when_enabled(self):
        redis_required_app = create_app(build_test_config(self.base_dir / 'redis_required', redis_required=True))
        client = redis_required_app.test_client()

        response = client.get('/ready')
        payload = response.get_json()

        self.assertEqual(response.status_code, 503)
        self.assertEqual(payload['status'], 'not_ready')
        self.assertTrue(payload['checks']['database']['ok'])
        self.assertTrue(payload['checks']['redis']['required'])
        self.assertFalse(payload['checks']['redis']['ok'])

    def test_app_boot_disables_sentry_when_dsn_is_unset(self):
        self.assertFalse(self.app.config.get('SENTRY_ENABLED'))

    def test_app_boot_initializes_sentry_when_dsn_is_configured(self):
        sentry_app = None

        class SentryEnabledConfig(build_test_config(Path(self.base_dir / 'sentry_enabled'))):
            SENTRY_DSN = 'https://examplePublicKey@o0.ingest.sentry.io/1'

        fake_sdk = SimpleNamespace(init=lambda **kwargs: None)

        with patch('app.monitoring._get_sentry_sdk', return_value=fake_sdk) as mock_sdk, patch(
            'app.monitoring._get_flask_integration', return_value=lambda: 'flask-integration'
        ):
            sentry_app = create_app(SentryEnabledConfig)

        self.assertIsNotNone(sentry_app)
        if sentry_app is None:
            self.fail('Expected app to be created with Sentry config')
        self.assertTrue(sentry_app.config.get('SENTRY_ENABLED'))
        self.assertTrue(mock_sdk.called)

    def test_admin_route_redirects_anonymous_users_to_login(self):
        response = self.client.get('/admin', follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertIn('/login', response.headers['Location'])

    def test_non_admin_user_is_blocked_from_admin_dashboard(self):
        self.register_user()

        response = self.client.get('/admin', follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/'))

    def test_admin_user_lands_on_admin_dashboard_after_login(self):
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')

        response = self.login_user('admin@example.com', 'Password1', follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/admin'))

    def test_register_create_project_and_open_manage_page(self):
        register_response = self.register_user()
        self.assertEqual(register_response.status_code, 302)

        create_response = self.client.post(
            '/create_project',
            data={'name': 'demo-project', 'description': 'Smoke test project'},
            follow_redirects=False,
        )

        self.assertEqual(create_response.status_code, 302)
        self.assertTrue(create_response.headers['Location'].endswith('/project/demo-project/manage'))

        manage_response = self.client.get('/project/demo-project/manage')
        self.assertEqual(manage_response.status_code, 200)
        self.assertIn(b'demo-project', manage_response.data)

    def test_index_uses_server_side_project_pagination(self):
        self.register_user()

        with self.app.app_context():
            for index in range(7):
                ProjectService.create_project('user_1', f'project-{index}', f'Project {index}')

        response = self.client.get('/?page=2&page_size=6')
        response_text = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('Showing 7-7 of 7 projects', response_text)
        self.assertIn('project-0', response_text)
        self.assertNotIn('project-6', response_text)

    def test_index_uses_server_side_project_search_and_sort(self):
        self.register_user()

        with self.app.app_context():
            ProjectService.create_project('user_1', 'zeta-project', 'zeta desc')
            ProjectService.create_project('user_1', 'alpha-project', 'contains match term')
            ProjectService.create_project('user_1', 'middle-project', 'other desc')

        response = self.client.get('/?q=match&sort=name_asc&page_size=6')
        response_text = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('1 total project', response_text)
        self.assertIn('alpha-project', response_text)
        self.assertNotIn('zeta-project', response_text)
        self.assertNotIn('middle-project', response_text)

    def test_index_handles_high_project_volume_with_server_pagination(self):
        self.register_user()

        with self.app.app_context():
            self.app.config['MAX_PROJECTS_PER_USER'] = 150
            for index in range(120):
                ProjectService.create_project('user_1', f'bulk-project-{index:03d}', f'Bulk Project {index}')

        response = self.client.get('/?page=3&page_size=24')
        response_text = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('120 total projects', response_text)
        self.assertIn('Showing 49-72 of 120 projects', response_text)
        self.assertIn('bulk-project-071', response_text)
        self.assertIn('bulk-project-048', response_text)
        self.assertNotIn('bulk-project-119', response_text)
        self.assertNotIn('bulk-project-010', response_text)

    def test_fresh_project_upload_does_not_show_rerun_message(self):
        with self.app.app_context():
            ProjectService.create_project('user_1', 'fresh-project', 'Fresh project')
            ProjectService.mark_videos_uploaded('user_1', 'fresh-project')
            state = ProjectService.serialize_workflow_state_for_user(
                ProjectService.load_workflow_state('user_1', 'fresh-project')
            )

        for step_key in ('rotation', 'keypoints', 'tracking', 'smoothing', 'dystonia'):
            self.assertEqual(state['step_error_details'].get(step_key, []), [])

    def test_upload_video_skips_unsupported_files_and_updates_video_count(self):
        self.register_user()
        with self.app.app_context():
            ProjectService.create_project('user_1', 'upload-mixed', 'Upload mixed files')

        response = self.client.post(
            '/project/upload-mixed/upload',
            data={
                'videos': [
                    (io.BytesIO(b'video-bytes'), 'clip.mp4'),
                    (io.BytesIO(b'not-a-video'), 'notes.txt'),
                ]
            },
            content_type='multipart/form-data',
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'1 videos uploaded successfully', response.data)
        self.assertIn(b'Skipped unsupported files: notes.txt', response.data)

        with self.app.app_context():
            project = ProjectService.get_project('user_1', 'upload-mixed')
            project_path = Path(ProjectService.get_project_path('user_1', 'upload-mixed'))

        if project is None:
            self.fail('Expected uploaded project config to exist')
        self.assertEqual(project['video_count'], 1)
        self.assertTrue((project_path / 'videos' / 'clip.mp4').exists())
        self.assertFalse((project_path / 'videos' / 'notes.txt').exists())

    def test_chunked_upload_init_chunk_finalize_persists_video(self):
        self.register_user()
        with self.app.app_context():
            ProjectService.create_project('user_1', 'chunked-project', 'Chunked upload project')

        content = b'abcdefghij'
        init_response = self.client.post(
            '/project/chunked-project/uploads/init',
            json={
                'filename': 'clip.mp4',
                'fileSize': len(content),
                'chunkSize': 4,
                'totalChunks': 3,
            },
        )

        self.assertEqual(init_response.status_code, 200)
        upload = init_response.get_json()['upload']
        upload_id = upload['uploadId']

        for chunk_index, chunk_bytes in enumerate((b'abcd', b'efgh', b'ij')):
            chunk_response = self.client.post(
                f'/project/chunked-project/uploads/{upload_id}/chunk',
                data={
                    'chunkIndex': str(chunk_index),
                    'chunk': (io.BytesIO(chunk_bytes), f'chunk-{chunk_index}.part'),
                },
                content_type='multipart/form-data',
            )
            self.assertEqual(chunk_response.status_code, 200)

        finalize_response = self.client.post(f'/project/chunked-project/uploads/{upload_id}/finalize')
        self.assertEqual(finalize_response.status_code, 200)

        with self.app.app_context():
            project = ProjectService.get_project('user_1', 'chunked-project')
            project_path = Path(ProjectService.get_project_path('user_1', 'chunked-project'))

        if project is None:
            self.fail('Expected chunked upload project config to exist')
        self.assertEqual(project['video_count'], 1)
        self.assertEqual((project_path / 'videos' / 'clip.mp4').read_bytes(), content)
        self.assertFalse((project_path / 'uploads' / 'incomplete' / upload_id).exists())

    def test_chunked_upload_init_reuses_existing_session_and_uploaded_chunks(self):
        self.register_user()
        with self.app.app_context():
            ProjectService.create_project('user_1', 'chunked-resume', 'Chunked resume project')

        metadata = {
            'filename': 'clip.mp4',
            'fileSize': 10,
            'chunkSize': 4,
            'totalChunks': 3,
        }
        first_init = self.client.post('/project/chunked-resume/uploads/init', json=metadata)
        self.assertEqual(first_init.status_code, 200)
        upload_id = first_init.get_json()['upload']['uploadId']

        first_chunk = self.client.post(
            f'/project/chunked-resume/uploads/{upload_id}/chunk',
            data={
                'chunkIndex': '0',
                'chunk': (io.BytesIO(b'abcd'), 'chunk-0.part'),
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(first_chunk.status_code, 200)

        second_init = self.client.post('/project/chunked-resume/uploads/init', json=metadata)
        self.assertEqual(second_init.status_code, 200)
        resumed_upload = second_init.get_json()['upload']
        self.assertEqual(resumed_upload['uploadId'], upload_id)
        self.assertEqual(resumed_upload['uploadedChunks'], [0])

    def test_upload_video_rejects_file_over_per_file_limit_without_saving_anything(self):
        self.register_user()
        with self.app.app_context():
            ProjectService.create_project('user_1', 'upload-too-large', 'Large upload')
            self.app.config['MAX_UPLOAD_BYTES_PER_FILE'] = 4

        response = self.client.post(
            '/project/upload-too-large/upload',
            data={'videos': [(io.BytesIO(b'12345'), 'clip.mp4')]},
            content_type='multipart/form-data',
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'is larger than the per-file upload limit', response.data)

        with self.app.app_context():
            project = ProjectService.get_project('user_1', 'upload-too-large')
            project_path = Path(ProjectService.get_project_path('user_1', 'upload-too-large'))

        if project is None:
            self.fail('Expected oversized upload project config to exist')
        self.assertEqual(project['video_count'], 0)
        self.assertFalse((project_path / 'videos' / 'clip.mp4').exists())

    def test_upload_video_stops_before_save_when_storage_quota_check_fails(self):
        self.register_user()
        with self.app.app_context():
            ProjectService.create_project('user_1', 'upload-quota', 'Quota upload')

        with patch('app.routes.ProjectService.ensure_storage_available', side_effect=ValueError('You do not have enough storage space for this upload.')), patch(
            'app.routes.VideoService.get_add_video'
        ) as mock_add_video:
            response = self.client.post(
                '/project/upload-quota/upload',
                data={'videos': [(io.BytesIO(b'1234'), 'clip.mp4')]},
                content_type='multipart/form-data',
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'You do not have enough storage space for this upload.', response.data)
        mock_add_video.assert_not_called()

        with self.app.app_context():
            project_path = Path(ProjectService.get_project_path('user_1', 'upload-quota'))
        self.assertFalse((project_path / 'videos' / 'clip.mp4').exists())

    def test_upload_video_shows_request_limit_message_when_batch_is_too_large(self):
        self.register_user()
        with self.app.app_context():
            ProjectService.create_project('user_1', 'upload-request-limit', 'Request limit upload')
            self.app.config['MAX_CONTENT_LENGTH'] = 1

        response = self.client.post(
            '/project/upload-request-limit/upload',
            data={'videos': [(io.BytesIO(b'12'), 'clip.mp4')]},
            content_type='multipart/form-data',
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'This upload is larger than the 1 B request limit.', response.data)

    def test_upload_request_limit_redirect_marks_error_as_app_origin(self):
        self.register_user()
        with self.app.app_context():
            ProjectService.create_project('user_1', 'upload-request-limit-header', 'Request limit header upload')
            self.app.config['MAX_CONTENT_LENGTH'] = 1

        response = self.client.post(
            '/project/upload-request-limit-header/upload',
            data={'videos': [(io.BytesIO(b'12'), 'clip.mp4')]},
            content_type='multipart/form-data',
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers.get('X-DxTonia-Error-Origin'), 'app')

    def test_create_project_shows_user_friendly_limit_message(self):
        self.register_user()
        with self.app.app_context():
            self.app.config['MAX_PROJECTS_PER_USER'] = 1
            ProjectService.create_project('user_1', 'existing-project', 'Existing project')

        response = self.client.post(
            '/create_project',
            data={'name': 'second-project', 'description': 'Too many projects'},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'You have reached your project limit (1 project).', response.data)

    def test_delete_video_removes_associated_state_results_and_updates_video_count(self):
        self.register_user()
        with self.app.app_context():
            ProjectService.create_project('user_1', 'delete-video-project', 'Delete video project')
            project_path = Path(ProjectService.get_project_path('user_1', 'delete-video-project'))
            (project_path / 'videos' / 'drop.mp4').write_bytes(b'drop-video')
            (project_path / 'videos' / 'keep.mp4').write_bytes(b'keep-video')
            (project_path / 'processed_videos').mkdir(parents=True, exist_ok=True)
            (project_path / 'processed_videos' / 'drop.mp4').write_bytes(b'processed-drop')
            (project_path / 'openpose_videos').mkdir(parents=True, exist_ok=True)
            (project_path / 'openpose_videos' / 'drop.avi').write_bytes(b'openpose-drop')
            (project_path / 'data' / 'raw_json' / 'drop').mkdir(parents=True, exist_ok=True)
            (project_path / 'data' / 'raw_json' / 'drop' / 'frame_0001.json').write_text('{}', encoding='utf-8')
            (project_path / 'data' / 'raw_json_backup' / 'drop').mkdir(parents=True, exist_ok=True)
            (project_path / 'data' / 'raw_json_backup' / 'drop' / 'frame_0001.json').write_text('{}', encoding='utf-8')

            project = ProjectService.get_project('user_1', 'delete-video-project')
            if project is None:
                self.fail('Expected delete-video project config to exist during setup')
            project['video_count'] = 2
            ProjectService.save_project_config('user_1', 'delete-video-project', project)

            ProjectService.set_patient_selection('user_1', 'delete-video-project', 5, video_name='drop.mp4')

            results_path = Path(ProjectService.get_results_file_path('user_1', 'delete-video-project'))
            with results_path.open('w', newline='') as csv_file:
                writer = csv.DictWriter(csv_file, fieldnames=['video', 'prediction'])
                writer.writeheader()
                writer.writerows([
                    {'video': 'drop.mp4', 'prediction': 1},
                    {'video': 'keep.mp4', 'prediction': 0},
                ])

            state = ProjectService.load_workflow_state('user_1', 'delete-video-project')
            state['pending_interventions'] = [
                {'step': 'tracking', 'video_name': 'drop.mp4'},
                {'step': 'tracking', 'video_name': 'keep.mp4'},
            ]
            state['intervention_history'] = [
                {'action': 'retry', 'video_name': 'drop.mp4'},
                {'action': 'retry', 'video_name': 'keep.mp4'},
            ]
            ProjectService.save_workflow_state('user_1', 'delete-video-project', state)

        response = self.client.post('/project/delete-video-project/delete_video/drop.mp4', follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Video drop.mp4 and associated data deleted', response.data)

        with self.app.app_context():
            project = ProjectService.get_project('user_1', 'delete-video-project')
            project_path = Path(ProjectService.get_project_path('user_1', 'delete-video-project'))
            patient_selection = ProjectService.load_patient_selection('user_1', 'delete-video-project') or {}
            state = ProjectService.load_workflow_state('user_1', 'delete-video-project')
            remaining_results = Path(ProjectService.get_results_file_path('user_1', 'delete-video-project')).read_text(encoding='utf-8')
            logs = ''.join(ProjectService.get_logs('user_1', 'delete-video-project'))

        if project is None:
            self.fail('Expected delete-video project config to exist after deletion')
        self.assertEqual(project['video_count'], 1)
        self.assertFalse((project_path / 'videos' / 'drop.mp4').exists())
        self.assertFalse((project_path / 'processed_videos' / 'drop.mp4').exists())
        self.assertFalse((project_path / 'openpose_videos' / 'drop.avi').exists())
        self.assertFalse((project_path / 'data' / 'raw_json' / 'drop').exists())
        self.assertFalse((project_path / 'data' / 'raw_json_backup' / 'drop').exists())
        self.assertTrue((project_path / 'videos' / 'keep.mp4').exists())
        self.assertNotIn('drop', patient_selection.get('video_patients', {}))
        self.assertEqual(len(state['pending_interventions']), 1)
        self.assertEqual(state['pending_interventions'][0]['video_name'], 'keep.mp4')
        self.assertEqual(len(state['intervention_history']), 1)
        self.assertEqual(state['intervention_history'][0]['video_name'], 'keep.mp4')
        self.assertNotIn('drop.mp4', remaining_results)
        self.assertIn('keep.mp4', remaining_results)
        self.assertIn('Deleted video and data: drop.mp4', logs)

    def test_tracking_report_returns_structured_error_payload_when_visualization_service_raises(self):
        self.register_user()
        with self.app.app_context():
            ProjectService.create_project('user_1', 'tracking-report-project', 'Tracking report')

        with patch('app.services.visualization_service.VisualizationService.get_tracking_quality_report', side_effect=RuntimeError('boom')):
            response = self.client.get('/project/tracking-report-project/tracking_report/sample-video')

        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        if payload is None:
            self.fail('Expected JSON payload from tracking report endpoint')
        self.assertEqual(payload['error'], 'Tracking report generation failed')
        self.assertEqual(payload['message'], 'boom')

    def test_list_project_videos_ignores_non_video_files_and_marks_missing_reports_as_processing(self):
        self.register_user()
        with self.app.app_context():
            ProjectService.create_project('user_1', 'list-videos-project', 'List videos project')
            project_path = Path(ProjectService.get_project_path('user_1', 'list-videos-project'))
            (project_path / 'processed_videos').mkdir(parents=True, exist_ok=True)
            (project_path / 'processed_videos' / 'alpha.mp4').write_bytes(b'alpha')
            (project_path / 'processed_videos' / 'beta.mov').write_bytes(b'beta')
            (project_path / 'processed_videos' / 'readme.txt').write_text('ignore', encoding='utf-8')

        def report_side_effect(_username, _project_name, video_name):
            if video_name == 'alpha':
                return {
                    'quality_score': 87,
                    'recommended_patient_id': 3,
                    'warnings': ['warning'],
                }
            return None

        with patch('app.services.visualization_service.VisualizationService.get_tracking_quality_report', side_effect=report_side_effect):
            response = self.client.get('/project/list-videos-project/videos')

        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        if payload is None:
            self.fail('Expected JSON payload from list videos endpoint')

        self.assertEqual(len(payload), 2)
        by_name = {item['name']: item for item in payload}
        self.assertIn('alpha', by_name)
        self.assertIn('beta', by_name)
        self.assertEqual(by_name['alpha']['status'], 'analyzed')
        self.assertEqual(by_name['alpha']['quality_score'], 87)
        self.assertEqual(by_name['alpha']['recommended_patient_id'], 3)
        self.assertEqual(by_name['beta']['status'], 'processing')
        self.assertIsNone(by_name['beta']['quality_score'])

    def test_existing_analysis_upload_invalidates_with_rerun_message(self):
        with self.app.app_context():
            ProjectService.create_project('user_1', 'existing-project', 'Existing project')
            ProjectService.set_workflow_step_state('user_1', 'existing-project', 'rotation', 'completed')
            ProjectService.mark_videos_uploaded('user_1', 'existing-project')
            state = ProjectService.serialize_workflow_state_for_user(
                ProjectService.load_workflow_state('user_1', 'existing-project')
            )

        self.assertEqual(
            state['step_error_details']['rotation'][0]['message'],
            'New videos were added after the last analysis. Rerun the automated workflow to process them.',
        )
        self.assertEqual(state['step_statuses']['rotation'], 'pending')

    def test_project_manage_truncates_large_log_output(self):
        self.register_user()

        with self.app.app_context():
            ProjectService.create_project('user_1', 'log-heavy-project', 'Many logs')
            for index in range(300):
                ProjectService.append_log('user_1', 'log-heavy-project', f'log line {index + 1}')

        response = self.client.get('/project/log-heavy-project/manage')
        response_text = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('Showing the latest 250 log lines.', response_text)
        self.assertIn('50 older lines hidden', response_text)
        self.assertIn('log line 300', response_text)
        self.assertNotIn('log line 42', response_text)

    def test_intervention_status_syncs_queued_job_to_running_from_rq(self):
        self.register_user()

        with self.app.app_context():
            ProjectService.create_project('user_1', 'queued-project', 'Queued project')
            project = ProjectService.get_project('user_1', 'queued-project')
            if project is None:
                self.fail('Expected project to exist after creation')
            project['video_count'] = 1
            ProjectService.save_project_config('user_1', 'queued-project', project)
            ProjectService.enqueue_workflow_run('user_1', 'queued-project', 'rotation', 'job-123', 'test-dxtonia')

        class FakeJob:
            def get_status(self, refresh=False):
                return 'started'

        with patch('app.services.project_service.create_redis_connection') as mock_connection, patch(
            'app.services.project_service.Job.fetch', return_value=FakeJob()
        ):
            mock_connection.return_value.close.return_value = None
            response = self.client.get('/project/queued-project/intervention/status')

        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        if payload is None:
            self.fail('Expected JSON payload from intervention status endpoint')
        self.assertEqual(payload['active_run']['status'], 'running')
        self.assertEqual(payload['step_statuses']['rotation'], 'running')

    def test_admin_can_delete_user_data_without_deleting_account(self):
        with self.app.app_context():
            admin = AuthService.create_user('admin@example.com', 'Password1')
            user = AuthService.create_user('member@example.com', 'Password1')
            ProjectService.create_project(user['storage_key'], 'sample-project', 'Sample')
            project_path = ProjectService.get_project_path(user['storage_key'], 'sample-project')

        self.login_user('admin@example.com', 'Password1')
        response = self.client.post(f"/admin/users/{user['id']}/delete-data", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertIsNotNone(AuthService.get_user_by_id(user['id']))
            self.assertFalse(os.path.exists(project_path))

    def test_admin_can_delete_user_account_and_data(self):
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')
            user = AuthService.create_user('member@example.com', 'Password1')
            ProjectService.create_project(user['storage_key'], 'sample-project', 'Sample')
            project_path = ProjectService.get_project_path(user['storage_key'], 'sample-project')

        self.login_user('admin@example.com', 'Password1')
        response = self.client.post(f"/admin/users/{user['id']}/delete", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertIsNone(AuthService.get_user_by_id(user['id']))
            self.assertFalse(os.path.exists(project_path))

    def test_admin_dashboard_shows_operational_metrics(self):
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')
            user = AuthService.create_user('member@example.com', 'Password1')
            ProjectService.create_project(user['storage_key'], 'metrics-project', 'Sample')
            project = ProjectService.get_project(user['storage_key'], 'metrics-project')
            if project is None:
                self.fail('Expected metrics project to exist')
            project['video_count'] = 1
            ProjectService.save_project_config(user['storage_key'], 'metrics-project', project)
            for index in range(5):
                job_id = f'metrics-job-{index + 1}'
                ProjectService.enqueue_workflow_run(user['storage_key'], 'metrics-project', 'rotation', job_id, 'test-dxtonia')
                ProjectService.mark_workflow_run_started(user['storage_key'], 'metrics-project', 'rotation', job_id=job_id, worker_name='worker-1')
                ProjectService.finish_workflow_run(
                    user['storage_key'],
                    'metrics-project',
                    'rotation',
                    'failed' if index % 2 == 0 else 'completed',
                    errors=['boom'] if index % 2 == 0 else [],
                    error_details=[{'message': 'boom', 'category': 'system', 'next_action': 'Retry'}] if index % 2 == 0 else [],
                    job_id=job_id,
                )
            ProjectService.enqueue_workflow_run(user['storage_key'], 'metrics-project', 'tracking', 'metrics-active-job', 'test-dxtonia')

        self.login_user('admin@example.com', 'Password1')

        class FakeQueue:
            count = 3

        with patch('app.queue.get_queue', return_value=FakeQueue()):
            response = self.client.get('/admin')

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Queue Health', response.data)
        self.assertIn(b'>3<', response.data)
        self.assertIn(b'Recent Failures', response.data)
        self.assertIn(b'metrics-project', response.data)
        self.assertIn(b'Category: system', response.data)
        self.assertIn(b'Step Durations', response.data)
        self.assertIn(b'Average:', response.data)
        self.assertIn(b'5 runs', response.data)
        self.assertIn(b'tracking', response.data)

    def test_admin_dashboard_shows_active_user_and_session_metrics(self):
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')
            member = AuthService.create_user('member@example.com', 'Password1')
            AuthService.create_session(member['id'])
            AuthService.create_session(member['id'])
            stale_token = AuthService.create_session(member['id'])
            stale_session = db.session.execute(
                db.select(UserSession).where(UserSession.session_token == AuthService._hash_session_token(stale_token))
            ).scalar_one()
            stale_session.created_at = '2000-01-01T00:00:00'
            stale_session.last_seen_at = '2000-01-01T00:00:00'
            db.session.commit()

        self.login_user('admin@example.com', 'Password1')

        class FakeQueue:
            count = 0

        with patch('app.queue.get_queue', return_value=FakeQueue()):
            response = self.client.get('/admin')

        response_text = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Active Users', response_text)
        self.assertIn('Active Sessions', response_text)
        self.assertIn('Recent Logins', response_text)
        self.assertIn('Users seen in the last 30 minutes', response_text)
        self.assertIn('Started in the last 24 hours', response_text)
        self.assertIn('member@example.com', response_text)
        self.assertIn('2 active', response_text)
        self.assertIn('Latest login:', response_text)

    def test_admin_dashboard_summarizes_high_project_volume(self):
        with self.app.app_context():
            self.app.config['MAX_PROJECTS_PER_USER'] = 150
            AuthService.create_user('admin@example.com', 'Password1')
            user = AuthService.create_user('member@example.com', 'Password1')
            for index in range(120):
                ProjectService.create_project(user['storage_key'], f'admin-bulk-project-{index:03d}', f'Admin Bulk {index}')

        self.login_user('admin@example.com', 'Password1')

        class FakeQueue:
            count = 0

        with patch('app.queue.get_queue', return_value=FakeQueue()):
            response = self.client.get('/admin')

        response_text = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('>120<', response_text)
        self.assertIn('Recently Updated Projects', response_text)
        self.assertIn('>10<', response_text)
        self.assertIn('admin-bulk-project-119', response_text)
        self.assertIn('admin-bulk-project-110', response_text)

    def test_admin_dashboard_shows_operational_alerts_and_failure_links(self):
        self.app.config.update(
            OPERATIONAL_ALERT_QUEUE_DEPTH_WARNING=1,
            OPERATIONAL_ALERT_QUEUE_DEPTH_CRITICAL=3,
            OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_WARNING_SECONDS=0,
            OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_CRITICAL_SECONDS=0,
            OPERATIONAL_ALERT_RECENT_FAILURE_WINDOW_SECONDS=60 * 60,
            OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_WARNING=1,
            OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_CRITICAL=2,
            OPERATIONAL_ALERT_NOTIFICATION_COOLDOWN_SECONDS=60 * 60,
        )
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')
            user = AuthService.create_user('member@example.com', 'Password1')
            ProjectService.create_project(user['storage_key'], 'alert-project', 'Sample')
            project = ProjectService.get_project(user['storage_key'], 'alert-project')
            if project is None:
                self.fail('Expected alert project to exist')
            project['video_count'] = 1
            ProjectService.save_project_config(user['storage_key'], 'alert-project', project)
            for index in range(2):
                job_id = f'alert-failed-job-{index + 1}'
                ProjectService.enqueue_workflow_run(user['storage_key'], 'alert-project', 'rotation', job_id, 'test-dxtonia')
                ProjectService.mark_workflow_run_started(user['storage_key'], 'alert-project', 'rotation', job_id=job_id, worker_name='worker-1')
                ProjectService.finish_workflow_run(
                    user['storage_key'],
                    'alert-project',
                    'rotation',
                    'failed',
                    errors=['boom'],
                    error_details=[{'message': 'boom', 'category': 'system', 'next_action': 'Retry'}],
                    job_id=job_id,
                )
            ProjectService.enqueue_workflow_run(user['storage_key'], 'alert-project', 'tracking', 'alert-queued-job', 'test-dxtonia')

        self.login_user('admin@example.com', 'Password1')

        class FakeQueue:
            count = 4

        with patch('app.queue.get_queue', return_value=FakeQueue()):
            response = self.client.get('/admin')

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Operational Alerts', response.data)
        self.assertIn(b'Queue backlog is growing', response.data)
        self.assertIn(b'Queued work is not starting', response.data)
        self.assertIn(b'Failures are repeating', response.data)
        self.assertIn(b'Inspect Project', response.data)
        self.assertIn(f'/admin/users/{user["id"]}/projects/alert-project'.encode(), response.data)

    def test_admin_dashboard_shows_operational_thresholds(self):
        self.app.config.update(
            OPERATIONAL_ALERT_QUEUE_DEPTH_WARNING=7,
            OPERATIONAL_ALERT_QUEUE_DEPTH_CRITICAL=11,
            OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_WARNING_SECONDS=12 * 60,
            OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_CRITICAL_SECONDS=25 * 60,
            OPERATIONAL_ALERT_RECENT_FAILURE_WINDOW_SECONDS=30 * 60,
            OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_WARNING=2,
            OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_CRITICAL=4,
        )
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')

        self.login_user('admin@example.com', 'Password1')

        class FakeQueue:
            count = 0

        with patch('app.queue.get_queue', return_value=FakeQueue()):
            response = self.client.get('/admin')

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Depth thresholds: warning at 7, critical at 11.', response.data)
        self.assertIn(b'Oldest queued age: warning at 12.0m, critical at 25.0m.', response.data)
        self.assertIn(b'Failure window: 30.0m with warning at 2 and critical at 4 failures.', response.data)

    def test_admin_dashboard_shows_backup_operations_panel(self):
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')

        self.login_user('admin@example.com', 'Password1')

        class FakeQueue:
            count = 0

        with patch('app.queue.get_queue', return_value=FakeQueue()):
            response = self.client.get('/admin')

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Backup Operations', response.data)
        self.assertIn(b'Create Backup Now', response.data)
        self.assertIn(b'Restore Safety', response.data)
        self.assertIn(b'Schedule:', response.data)
        self.assertIn(b'python scripts/backup_schedule.py', response.data)
        self.assertIn(b'Recent Backup Activity', response.data)
        self.assertIn(b'Schedule Log', response.data)
        self.assertIn(b'Recent Admin Backup Actions', response.data)

    def test_admin_dashboard_shows_recent_backup_activity_and_schedule_log(self):
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')

        log_path = self.base_dir / '.run' / 'backup-schedule.log'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text('Created backup: scheduled-backup\nManifest: /tmp/manifest.json\n', encoding='utf-8')

        self.login_user('admin@example.com', 'Password1')
        self.client.post('/admin/backups/create', follow_redirects=False)
        response = self.client.get('/admin')

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Recent Backup Activity', response.data)
        self.assertIn(b'created', response.data)
        self.assertIn(b'Schedule Log', response.data)
        self.assertIn(b'Created backup: scheduled-backup', response.data)
        self.assertIn(b'Latest scheduled backup completed successfully.', response.data)
        self.assertIn(b'>success<', response.data)

    def test_admin_dashboard_marks_scheduler_log_failures(self):
        self.app.config['BACKUP_SCHEDULE_ENABLED'] = True
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')

        log_path = self.base_dir / '.run' / 'backup-schedule.log'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text('Traceback (most recent call last):\nRuntimeError: backup failed\n', encoding='utf-8')

        self.login_user('admin@example.com', 'Password1')
        response = self.client.get('/admin')

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Latest scheduled backup appears to have failed.', response.data)
        self.assertIn(b'>failure<', response.data)
        self.assertIn(b'Traceback (most recent call last):', response.data)
        self.assertIn(b'Scheduled backups need attention.', response.data)

    def test_admin_dashboard_warns_when_enabled_schedule_has_no_successful_run(self):
        self.app.config['BACKUP_SCHEDULE_ENABLED'] = True
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')

        self.login_user('admin@example.com', 'Password1')
        response = self.client.get('/admin')

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'No successful scheduled backup detected yet.', response.data)

    def test_admin_dashboard_warns_when_successful_schedule_log_is_stale(self):
        self.app.config['BACKUP_SCHEDULE_ENABLED'] = True
        self.app.config['BACKUP_SCHEDULE_MAX_AGE_SECONDS'] = 60
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')

        log_path = self.base_dir / '.run' / 'backup-schedule.log'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text('Created backup: scheduled-backup\n', encoding='utf-8')
        stale_timestamp = time.time() - 120
        os.utime(log_path, (stale_timestamp, stale_timestamp))

        self.login_user('admin@example.com', 'Password1')
        response = self.client.get('/admin')

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Scheduled backups look stale.', response.data)

    def test_admin_can_create_backup_from_dashboard(self):
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')

        self.login_user('admin@example.com', 'Password1')
        response = self.client.post('/admin/backups/create', follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        backup_dirs = [path for path in (self.base_dir / 'backups').iterdir() if path.is_dir()]
        self.assertEqual(len(backup_dirs), 1)
        self.assertTrue((backup_dirs[0] / 'manifest.json').is_file())

        dashboard_response = self.client.get('/admin')
        self.assertIn(b'Created backup', dashboard_response.data)
        self.assertIn(b'create', dashboard_response.data)

        activity_log_path = self.base_dir / 'instance' / 'admin-backup-activity.json'
        self.assertTrue(activity_log_path.is_file())
        self.assertIn('Created backup', activity_log_path.read_text(encoding='utf-8'))

    def test_admin_backup_activity_persists_across_app_restart(self):
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')

        self.login_user('admin@example.com', 'Password1')
        create_response = self.client.post('/admin/backups/create', follow_redirects=False)
        self.assertEqual(create_response.status_code, 302)

        restarted_app = create_app(build_test_config(self.base_dir))
        restarted_client = restarted_app.test_client()
        response = restarted_client.post(
            '/login',
            data={'email': 'admin@example.com', 'password': 'Password1'},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)

        dashboard_response = restarted_client.get('/admin')
        self.assertEqual(dashboard_response.status_code, 200)
        self.assertIn(b'Recent Admin Backup Actions', dashboard_response.data)
        self.assertIn(b'Created backup', dashboard_response.data)

    def test_admin_can_view_backup_manifest_from_dashboard(self):
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')

        self.login_user('admin@example.com', 'Password1')
        create_response = self.client.post('/admin/backups/create', follow_redirects=False)
        self.assertEqual(create_response.status_code, 302)

        backup_dirs = sorted(path for path in (self.base_dir / 'backups').iterdir() if path.is_dir())
        self.assertEqual(len(backup_dirs), 1)

        response = self.client.get(f'/admin/backups/{backup_dirs[0].name}/manifest')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'application/json')
        self.assertIn('backup_name', response.get_data(as_text=True))

        dashboard_response = self.client.get('/admin')
        self.assertIn(b'View Manifest', dashboard_response.data)

    def test_admin_can_restore_backup_from_dashboard(self):
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')

        self.login_user('admin@example.com', 'Password1')
        create_response = self.client.post('/admin/backups/create', follow_redirects=False)
        self.assertEqual(create_response.status_code, 302)

        backup_dirs = sorted(path for path in (self.base_dir / 'backups').iterdir() if path.is_dir())
        self.assertEqual(len(backup_dirs), 1)
        backup_name = backup_dirs[0].name

        uploads_file = self.base_dir / 'uploads' / 'restore-me.txt'
        uploads_file.write_text('live', encoding='utf-8')
        with self.app.app_context():
            AuthService.create_user('member@example.com', 'Password1')

        response = self.client.post(
            '/admin/backups/restore',
            data={'backup_name': backup_name, 'confirm_backup_name': backup_name},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(uploads_file.exists())
        with sqlite3.connect(self.base_dir / 'instance' / 'dxtonia.sqlite3') as connection:
            user_count = connection.execute('SELECT COUNT(*) FROM users').fetchone()[0]
        self.assertEqual(user_count, 2)

        response = self.client.post(
            '/admin/backups/restore',
            data={
                'backup_name': backup_name,
                'confirm_backup_name': backup_name,
                'confirm_stack_stopped': 'yes',
                'confirm_overwrite': 'yes',
            },
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(uploads_file.exists())
        with sqlite3.connect(self.base_dir / 'instance' / 'dxtonia.sqlite3') as connection:
            user_count = connection.execute('SELECT COUNT(*) FROM users').fetchone()[0]
        self.assertEqual(user_count, 1)

        dashboard_response = self.client.get('/admin')
        self.assertIn(b'Restored backup', dashboard_response.data)
        self.assertIn(b'restore', dashboard_response.data)

    def test_admin_project_detail_shows_failure_timeline(self):
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')
            user = AuthService.create_user('member@example.com', 'Password1')
            ProjectService.create_project(user['storage_key'], 'timeline-project', 'Sample')
            for index in range(4):
                job_id = f'timeline-job-{index + 1}'
                ProjectService.enqueue_workflow_run(user['storage_key'], 'timeline-project', 'rotation', job_id, 'test-dxtonia')
                ProjectService.mark_workflow_run_started(user['storage_key'], 'timeline-project', 'rotation', job_id=job_id, worker_name='worker-1')
                ProjectService.finish_workflow_run(
                    user['storage_key'],
                    'timeline-project',
                    'rotation',
                    'failed',
                    errors=['boom'],
                    error_details=[{'message': 'boom', 'category': 'system', 'next_action': 'Retry'}],
                    job_id=job_id,
                )

        self.login_user('admin@example.com', 'Password1')
        response = self.client.get(f'/admin/users/{user["id"]}/projects/timeline-project')

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Recent Failure Timeline', response.data)
        self.assertIn(b'archived', response.data)
        self.assertIn(b'retained', response.data)

    def test_admin_dashboard_handles_redis_metrics_unavailable(self):
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')

        self.login_user('admin@example.com', 'Password1')

        with patch('app.queue.get_queue', side_effect=RuntimeError('redis unavailable')):
            response = self.client.get('/admin')

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Redis unavailable', response.data)
        self.assertIn(b'Unavailable', response.data)

    def test_project_tracking_report_returns_empty_json_when_no_reports_exist(self):
        with self.app.app_context():
            user = AuthService.create_user('user@example.com', 'Password1')
            ProjectService.create_project(user['storage_key'], 'empty-reports', 'No tracking yet')

        self.login_user('user@example.com', 'Password1')
        response = self.client.get('/project/empty-reports/tracking_report')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {})

    def test_download_results_pdf_and_kinematics_csv(self):
        import json

        with self.app.app_context():
            user = AuthService.create_user('user@example.com', 'Password1')
            ProjectService.create_project(user['storage_key'], 'export-demo', 'Exports test')
            project_path = Path(ProjectService.get_project_path(user['storage_key'], 'export-demo'))
            (project_path / 'dystonia_results.csv').write_text(
                'Project Name,Video Name,Selected Patient ID,Dystonia Detected,Result Summary,Analysis Timestamp\n'
                'export-demo,clip1,0,Yes,Detected patterns,2026-12-21T12:00:00\n',
                encoding='utf-8',
            )
            frame_dir = project_path / 'data' / 'raw_json' / 'clip1'
            frame_dir.mkdir(parents=True, exist_ok=True)
            keypoints = [0.0] * 75
            keypoints[10 * 3] = 100.0
            keypoints[10 * 3 + 1] = 200.0
            keypoints[11 * 3] = 105.0
            keypoints[11 * 3 + 1] = 300.0
            (frame_dir / 'frame_000.json').write_text(
                json.dumps({'people': [{'person_id': 0, 'pose_keypoints_2d': keypoints}]}),
                encoding='utf-8',
            )

        self.login_user('user@example.com', 'Password1')

        pdf_resp = self.client.get('/project/export-demo/download_results_pdf')
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp.mimetype, 'application/pdf')
        self.assertTrue(pdf_resp.data.startswith(b'%PDF'))

        kin_resp = self.client.get('/project/export-demo/download_kinematics')
        self.assertEqual(kin_resp.status_code, 200)
        self.assertEqual(kin_resp.mimetype, 'text/csv')
        kin_text = kin_resp.get_data(as_text=True)
        self.assertIn('video_name,subject_id,frame_index,rknee_x,rknee_y', kin_text)
        self.assertIn('clip1,0,0,100.0,200.0', kin_text)

    def test_self_service_data_and_account_deletion(self):
        with self.app.app_context():
            member = AuthService.create_user('member@example.com', 'Password1')
            ProjectService.create_project(member['storage_key'], 'member-proj', 'Delete me')

        self.login_user('member@example.com', 'Password1')

        # Blocked when a workflow job is active
        with self.app.app_context():
            ProjectService.enqueue_workflow_run(member['storage_key'], 'member-proj', 'rotation', 'job-del-1', 'test-dxtonia')
        blocked = self.client.post('/account/delete-data', follow_redirects=True)
        self.assertEqual(blocked.status_code, 200)
        self.assertIn(b'active workflow', blocked.data.lower())

        # Clear active run, delete data while preserving account
        with self.app.app_context():
            ProjectService.cancel_workflow_run(member['storage_key'], 'member-proj', 'rotation', 'test', job_id='job-del-1')
        deleted_data = self.client.post('/account/delete-data', follow_redirects=True)
        self.assertEqual(deleted_data.status_code, 200)
        with self.app.app_context():
            self.assertEqual(ProjectService.list_projects(member['storage_key']), [])
            self.assertIsNotNone(AuthService.get_user_by_id(member['id']))

        # Wrong email confirmation rejects account deletion
        wrong_email = self.client.post('/account/delete', data={'confirm_email': 'wrong@example.com'}, follow_redirects=True)
        self.assertEqual(wrong_email.status_code, 200)
        with self.app.app_context():
            self.assertIsNotNone(AuthService.get_user_by_id(member['id']))

        # Matching email deletes account
        ok_delete = self.client.post('/account/delete', data={'confirm_email': 'member@example.com'}, follow_redirects=False)
        self.assertEqual(ok_delete.status_code, 302)
        with self.app.app_context():
            self.assertIsNone(AuthService.get_user_by_id(member['id']))

    def test_admin_cannot_self_delete_account(self):
        with self.app.app_context():
            admin = AuthService.create_user('admin@example.com', 'Password1')

        self.login_user('admin@example.com', 'Password1')
        response = self.client.post('/account/delete', data={'confirm_email': 'admin@example.com'}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'admin accounts cannot be deleted', response.data.lower())
        with self.app.app_context():
            self.assertIsNotNone(AuthService.get_user_by_id(admin['id']))


if __name__ == '__main__':
    unittest.main()
