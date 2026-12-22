import csv
import html
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import create_app
from rq.exceptions import NoSuchJobError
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


class WorkflowRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmpdir.name)
        self.app = create_app(build_test_config(self.base_dir))
        self.client = self.app.test_client()
        self.register_user()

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

    def create_project(self, name, description='Regression test project'):
        with self.app.app_context():
            ProjectService.create_project('user_1', name, description)

    def create_video_file(self, name, filename='sample.mp4'):
        with self.app.app_context():
            video_path = Path(ProjectService.get_project_path('user_1', name)) / 'videos' / filename
            video_path.parent.mkdir(parents=True, exist_ok=True)
            video_path.write_bytes(b'fake-video-bytes')

    def write_results_csv(self, name, rows):
        with self.app.app_context():
            results_path = Path(ProjectService.get_results_file_path('user_1', name))
            results_path.parent.mkdir(parents=True, exist_ok=True)
            with results_path.open('w', newline='') as csv_file:
                writer = csv.DictWriter(csv_file, fieldnames=['video', 'prediction'])
                writer.writeheader()
                writer.writerows(rows)

    def enqueue_active_run(self, name, step='rotation', job_id='job-123'):
        with self.app.app_context():
            ProjectService.enqueue_workflow_run('user_1', name, step, job_id, 'test-dxtonia')

    def create_member_project(self, project_name='member-project'):
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')
            member = AuthService.create_user('member@example.com', 'Password1')
            ProjectService.create_project(member['storage_key'], project_name, 'Sample')
            video_path = Path(ProjectService.get_project_path(member['storage_key'], project_name)) / 'videos' / 'sample.mp4'
            video_path.write_bytes(b'fake-video-bytes')
        self.login_user('admin@example.com', 'Password1')
        return member

    def extract_logged_events(self, *mocks):
        events = []
        for mock in mocks:
            for call in mock.call_args_list:
                if not call.args:
                    continue
                payload = call.args[0]
                if not isinstance(payload, str):
                    continue
                try:
                    parsed = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if 'event' in parsed:
                    events.append(parsed)
        return events

    def test_project_open_routes_to_manage_when_no_videos_exist(self):
        self.create_project('no-videos')

        response = self.client.get('/project/no-videos', follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/project/no-videos/manage'))

    def test_project_open_routes_to_workflow_when_videos_exist_without_valid_results(self):
        self.create_project('needs-workflow')
        self.create_video_file('needs-workflow', filename='clip-a.mp4')

        response = self.client.get('/project/needs-workflow', follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/project/needs-workflow/workflow'))

    def test_project_open_routes_to_results_when_valid_results_exist(self):
        self.create_project('ready-results')
        self.create_video_file('ready-results')
        self.write_results_csv('ready-results', [{'video': 'sample.mp4', 'prediction': 1}])

        response = self.client.get('/project/ready-results', follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/project/ready-results/results'))

    def test_project_open_handles_corrupt_config_and_workflow_state(self):
        self.create_project('corrupt-project')
        with self.app.app_context():
            project_path = Path(ProjectService.get_project_path('user_1', 'corrupt-project'))
            (project_path / 'config.json').write_text('{not-valid-json', encoding='utf-8')
            (project_path / 'workflow_state.json').write_text('{still-bad-json', encoding='utf-8')

        response = self.client.get('/project/corrupt-project', follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/project/corrupt-project/manage'))

    def test_delete_project_is_blocked_while_workflow_job_is_active(self):
        self.create_project('busy-project')
        self.enqueue_active_run('busy-project')

        response = self.client.post('/project/busy-project/delete', follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Stop the active workflow job before deleting this project', response.data)
        with self.app.app_context():
            self.assertIsNotNone(ProjectService.get_project('user_1', 'busy-project'))

    def test_rename_project_is_blocked_while_workflow_job_is_active(self):
        self.create_project('rename-busy')
        self.enqueue_active_run('rename-busy')

        response = self.client.post(
            '/project/rename-busy/update',
            data={'name': 'renamed-project', 'description': 'Updated'},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Stop the active workflow job before renaming this project', response.data)
        with self.app.app_context():
            self.assertIsNotNone(ProjectService.get_project('user_1', 'rename-busy'))
            self.assertIsNone(ProjectService.get_project('user_1', 'renamed-project'))

    def test_intervention_status_sanitizes_failed_messages_for_users(self):
        self.create_project('failed-project')
        with self.app.app_context():
            ProjectService.finish_workflow_run(
                'user_1',
                'failed-project',
                'rotation',
                'failed',
                errors=['ERROR: ffmpeg blew up with internal trace'],
                error_details=[{
                    'message': 'ERROR: ffmpeg blew up with internal trace',
                    'category': 'system',
                    'next_action': 'Ask an administrator to inspect the logs.',
                }],
            )

        response = self.client.get('/project/failed-project/intervention/status')
        payload = response.get_json()

        self.assertEqual(response.status_code, 200)
        if payload is None:
            self.fail('Expected JSON payload from intervention status endpoint')
        self.assertEqual(payload['step_statuses']['rotation'], 'failed')
        self.assertEqual(
            payload['step_error_details']['rotation'][0]['message'],
            'Analysis failed. Please try again or contact the administrator.',
        )
        self.assertNotIn('ffmpeg blew up', payload['step_error_details']['rotation'][0]['message'])

    def test_intervention_status_exposes_waiting_for_intervention_state(self):
        self.create_project('waiting-project')
        with self.app.app_context():
            ProjectService.set_pending_interventions(
                'user_1',
                'waiting-project',
                [{
                    'id': 'tracking-sample',
                    'step': 'tracking',
                    'type': 'patient_selection',
                    'video_name': 'sample.mp4',
                    'reason': 'low confidence',
                    'details': {'confidence': 0.4},
                    'actions': ['select_patient', 'retry'],
                }],
            )

        response = self.client.get('/project/waiting-project/intervention/status')
        payload = response.get_json()

        self.assertEqual(response.status_code, 200)
        if payload is None:
            self.fail('Expected JSON payload from intervention status endpoint')
        self.assertEqual(payload['step_statuses']['tracking'], 'waiting_for_intervention')
        self.assertEqual(len(payload['pending_interventions']), 1)
        self.assertEqual(payload['pending_interventions'][0]['video_name'], 'sample.mp4')

    def test_workflow_start_rejects_invalid_step(self):
        self.create_project('invalid-step-project')

        with patch('app.routes._enqueue_workflow_step_for_project') as mock_enqueue:
            response = self.client.post(
                '/project/invalid-step-project/workflow/start',
                json={'step': 'not-a-real-step'},
            )

        payload = response.get_json()
        self.assertEqual(response.status_code, 400)
        if payload is None:
            self.fail('Expected JSON payload from workflow start endpoint')
        self.assertEqual(payload['error'], 'Invalid workflow step.')
        mock_enqueue.assert_not_called()

    def test_workflow_start_uses_default_incomplete_step_when_omitted(self):
        self.create_project('default-step-project')
        with self.app.app_context():
            ProjectService.set_workflow_step_state('user_1', 'default-step-project', 'rotation', 'completed')

        with patch(
            'app.routes._enqueue_workflow_step_for_project',
            return_value=({'success': True, 'step': 'keypoints'}, 200),
        ) as mock_enqueue:
            response = self.client.post('/project/default-step-project/workflow/start', json={})

        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        if payload is None:
            self.fail('Expected JSON payload from workflow start endpoint')
        self.assertEqual(payload['step'], 'keypoints')
        mock_enqueue.assert_called_once_with('user_1', 'default-step-project', 'keypoints')

    def test_workflow_start_blocks_when_project_has_no_videos(self):
        self.create_project('no-workflow-videos')

        response = self.client.post(
            '/project/no-workflow-videos/workflow/start',
            json={'step': 'rotation'},
        )

        payload = response.get_json()
        self.assertEqual(response.status_code, 400)
        if payload is None:
            self.fail('Expected JSON payload from workflow start endpoint')
        self.assertEqual(payload['error'], 'Upload videos before starting workflow processing.')

    def test_intervention_select_patient_resolves_matching_pending_interventions(self):
        self.create_project('patient-choice-project')
        with self.app.app_context():
            ProjectService.set_pending_interventions(
                'user_1',
                'patient-choice-project',
                [
                    {
                        'id': 'tracking-sample-1',
                        'step': 'tracking',
                        'type': 'patient_selection',
                        'video_name': 'sample.mp4',
                        'actions': ['select_patient', 'retry'],
                    },
                    {
                        'id': 'tracking-sample-2',
                        'step': 'tracking',
                        'type': 'manual_review',
                        'video_name': 'sample.mp4',
                        'actions': ['select_patient', 'retry'],
                    },
                    {
                        'id': 'rotation-other',
                        'step': 'rotation',
                        'type': 'retry_required',
                        'video_name': 'other.mp4',
                        'actions': ['retry'],
                    },
                ],
            )

        response = self.client.post(
            '/project/patient-choice-project/intervention',
            json={
                'step': 'tracking',
                'action': 'select_patient',
                'video_name': 'sample.mp4',
                'person_id': 7,
            },
        )

        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        if payload is None:
            self.fail('Expected JSON payload from intervention endpoint')
        self.assertTrue(payload['success'])
        self.assertEqual(payload['remaining_interventions'], 1)

        with self.app.app_context():
            state = ProjectService.load_workflow_state('user_1', 'patient-choice-project')
            patient_selection = ProjectService.load_patient_selection('user_1', 'patient-choice-project')

        self.assertEqual(len(state['pending_interventions']), 1)
        self.assertEqual(state['pending_interventions'][0]['step'], 'rotation')
        self.assertEqual(state['step_statuses']['tracking'], 'completed')
        self.assertEqual(patient_selection['video_patients']['sample']['selected_id'], 7)
        self.assertEqual(len(state['intervention_history']), 1)
        self.assertEqual(state['intervention_history'][0]['action'], 'select_patient')
        self.assertEqual(state['intervention_history'][0]['person_id'], 7)
        self.assertEqual(state['intervention_history'][0]['resolved_count'], 2)
        self.assertEqual(len(state['intervention_history'][0]['resolved_interventions']), 2)

    def test_intervention_retry_marks_retry_requested_and_keeps_unrelated_pending(self):
        self.create_project('retry-intervention-project')
        with self.app.app_context():
            ProjectService.set_pending_interventions(
                'user_1',
                'retry-intervention-project',
                [
                    {
                        'id': 'tracking-sample',
                        'step': 'tracking',
                        'type': 'patient_selection',
                        'video_name': 'sample.mp4',
                        'actions': ['retry'],
                    },
                    {
                        'id': 'rotation-other',
                        'step': 'rotation',
                        'type': 'retry_required',
                        'video_name': 'other.mp4',
                        'actions': ['retry'],
                    },
                ],
            )

        response = self.client.post(
            '/project/retry-intervention-project/intervention',
            json={
                'step': 'tracking',
                'action': 'retry',
                'video_name': 'sample.mp4',
            },
        )

        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        if payload is None:
            self.fail('Expected JSON payload from intervention endpoint')
        self.assertTrue(payload['success'])
        self.assertEqual(payload['remaining_interventions'], 1)

        with self.app.app_context():
            state = ProjectService.load_workflow_state('user_1', 'retry-intervention-project')

        self.assertEqual(state['step_statuses']['tracking'], 'retry_requested')
        self.assertEqual(len(state['pending_interventions']), 1)
        self.assertEqual(state['pending_interventions'][0]['step'], 'rotation')

    def test_admin_delete_user_data_is_blocked_when_user_has_active_run(self):
        member = self.create_member_project()
        with self.app.app_context():
            ProjectService.enqueue_workflow_run(
                member['storage_key'],
                'member-project',
                'rotation',
                'member-job-1',
                'test-dxtonia',
            )

        response = self.client.post(f"/admin/users/{member['id']}/delete-data", follow_redirects=True)
        response_text = html.unescape(response.get_data(as_text=True))

        self.assertEqual(response.status_code, 200)
        self.assertIn("Stop the user's active workflow jobs before deleting stored project data.", response_text)
        with self.app.app_context():
            self.assertIsNotNone(AuthService.get_user_by_id(member['id']))
            self.assertIsNotNone(ProjectService.get_project(member['storage_key'], 'member-project'))

    def test_admin_dashboard_syncs_project_status_from_queued_to_running(self):
        member = self.create_member_project()
        with self.app.app_context():
            ProjectService.enqueue_workflow_run(
                member['storage_key'],
                'member-project',
                'rotation',
                'member-job-2',
                'test-dxtonia',
            )

        class FakeJob:
            def get_status(self, refresh=False):
                return 'started'

        with patch('app.services.project_service.create_redis_connection') as mock_connection, patch(
            'app.services.project_service.Job.fetch', return_value=FakeJob()
        ):
            mock_connection.return_value.close.return_value = None
            response = self.client.get('/admin')
        response_text = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('>rotation<', response_text)
        self.assertIn('>running<', response_text)

    def test_revoked_session_requires_login_again(self):
        with self.app.app_context():
            admin = AuthService.create_user('admin@example.com', 'Password1')

        self.login_user('admin@example.com', 'Password1')
        with self.client.session_transaction() as flask_session:
            revoked_token = flask_session.get('session_token')

        logout_response = self.client.post('/logout', follow_redirects=False)
        self.assertEqual(logout_response.status_code, 302)

        with self.client.session_transaction() as flask_session:
            flask_session['user_id'] = admin['id']
            flask_session['email'] = admin['email']
            flask_session['full_name'] = admin.get('full_name')
            flask_session['username'] = admin['storage_key']
            flask_session['is_admin'] = True
            flask_session['session_token'] = revoked_token

        response = self.client.get('/admin', follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertIn('/login', response.headers['Location'])

    def test_admin_can_cancel_queued_workflow_job_from_project_detail(self):
        member = self.create_member_project('queued-admin-project')
        with self.app.app_context():
            ProjectService.enqueue_workflow_run(
                member['storage_key'],
                'queued-admin-project',
                'rotation',
                'queued-job-1',
                'test-dxtonia',
            )

        class FakeJob:
            def get_status(self):
                return 'queued'

            def cancel(self):
                return None

        with patch('app.routes.Job.fetch', return_value=FakeJob()):
            response = self.client.post(
                f"/admin/users/{member['id']}/projects/queued-admin-project/workflow/cancel",
                follow_redirects=True,
            )

        response_text = html.unescape(response.get_data(as_text=True))
        self.assertEqual(response.status_code, 200)
        self.assertIn('Cancelled workflow step rotation.', response_text)
        with self.app.app_context():
            state = ProjectService.load_workflow_state(member['storage_key'], 'queued-admin-project')
            self.assertIsNone(state.get('active_run'))
            self.assertEqual(state['step_statuses']['rotation'], 'cancelled')

    def test_admin_can_cancel_running_workflow_job_from_project_detail(self):
        member = self.create_member_project('running-admin-project')
        with self.app.app_context():
            ProjectService.enqueue_workflow_run(
                member['storage_key'],
                'running-admin-project',
                'rotation',
                'running-job-1',
                'test-dxtonia',
            )

        class FakeJob:
            def get_status(self):
                return 'started'

        with patch('app.routes.Job.fetch', return_value=FakeJob()), patch('app.routes.send_stop_job_command') as mock_stop:
            response = self.client.post(
                f"/admin/users/{member['id']}/projects/running-admin-project/workflow/cancel",
                follow_redirects=True,
            )

        response_text = html.unescape(response.get_data(as_text=True))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(mock_stop.called)
        self.assertIn('Cancelled workflow step rotation.', response_text)

    def test_admin_cancel_running_workflow_returns_warning_when_stop_fails(self):
        member = self.create_member_project('stop-failure-admin-project')
        with self.app.app_context():
            ProjectService.enqueue_workflow_run(
                member['storage_key'],
                'stop-failure-admin-project',
                'rotation',
                'stop-failure-job-1',
                'test-dxtonia',
            )

        class FakeJob:
            def get_status(self):
                return 'started'

        with patch('app.routes.Job.fetch', return_value=FakeJob()), patch(
            'app.routes.send_stop_job_command',
            side_effect=RuntimeError('stop failed'),
        ):
            response = self.client.post(
                f"/admin/users/{member['id']}/projects/stop-failure-admin-project/workflow/cancel",
                follow_redirects=True,
            )

        response_text = html.unescape(response.get_data(as_text=True))
        self.assertEqual(response.status_code, 200)
        self.assertIn('Unable to stop the running workflow job.', response_text)
        with self.app.app_context():
            state = ProjectService.load_workflow_state(member['storage_key'], 'stop-failure-admin-project')
        self.assertIsNotNone(state.get('active_run'))
        self.assertEqual(state['active_run']['job_id'], 'stop-failure-job-1')
        self.assertEqual(state['step_statuses']['rotation'], 'queued')

    def test_admin_can_clear_stale_workflow_state_when_queue_record_is_missing(self):
        member = self.create_member_project('stale-admin-project')
        with self.app.app_context():
            ProjectService.enqueue_workflow_run(
                member['storage_key'],
                'stale-admin-project',
                'rotation',
                'stale-job-1',
                'test-dxtonia',
            )

        with patch('app.services.project_service.create_redis_connection') as mock_connection, patch(
            'app.services.project_service.Job.fetch', side_effect=NoSuchJobError
        ):
            mock_connection.return_value.close.return_value = None
            response = self.client.post(
                f"/admin/users/{member['id']}/projects/stale-admin-project/workflow/clear-stale",
                follow_redirects=True,
            )

        response_text = html.unescape(response.get_data(as_text=True))
        self.assertEqual(response.status_code, 200)
        self.assertIn('Cleared stale workflow state for step rotation.', response_text)
        with self.app.app_context():
            state = ProjectService.load_workflow_state(member['storage_key'], 'stale-admin-project')
            self.assertIsNone(state.get('active_run'))
            self.assertEqual(state['step_statuses']['rotation'], 'cancelled')

    def test_admin_requeue_is_blocked_until_stale_state_is_cleared(self):
        member = self.create_member_project('stale-requeue-project')
        with self.app.app_context():
            ProjectService.enqueue_workflow_run(
                member['storage_key'],
                'stale-requeue-project',
                'rotation',
                'stale-job-2',
                'test-dxtonia',
            )

        with patch('app.services.project_service.create_redis_connection') as mock_connection, patch(
            'app.services.project_service.Job.fetch', side_effect=NoSuchJobError
        ):
            mock_connection.return_value.close.return_value = None
            response = self.client.post(
                f"/admin/users/{member['id']}/projects/stale-requeue-project/workflow/requeue",
                follow_redirects=True,
            )

        response_text = html.unescape(response.get_data(as_text=True))
        self.assertEqual(response.status_code, 200)
        self.assertIn('Clear the stale workflow state before requeueing this step.', response_text)

    def test_admin_can_requeue_latest_step_after_project_is_clear(self):
        member = self.create_member_project('requeue-admin-project')
        with self.app.app_context():
            ProjectService.finish_workflow_run(
                member['storage_key'],
                'requeue-admin-project',
                'rotation',
                'failed',
                errors=['failed once'],
                error_details=[{'message': 'failed once', 'category': 'system', 'next_action': 'Retry'}],
                job_id='old-job-1',
            )

        class FakeEnqueuedJob:
            id = 'new-job-1'

        class FakeQueue:
            def enqueue(self, *args, **kwargs):
                return FakeEnqueuedJob()

        with patch('app.queue.get_queue', return_value=FakeQueue()):
            response = self.client.post(
                f"/admin/users/{member['id']}/projects/requeue-admin-project/workflow/requeue",
                follow_redirects=True,
            )

        response_text = html.unescape(response.get_data(as_text=True))
        self.assertEqual(response.status_code, 200)
        self.assertIn('Requeued workflow step rotation.', response_text)
        with self.app.app_context():
            state = ProjectService.load_workflow_state(member['storage_key'], 'requeue-admin-project')
            self.assertEqual(state['active_run']['step'], 'rotation')
            self.assertEqual(state['active_run']['status'], 'queued')
            self.assertTrue(state['run_history'][-1]['job_id'].startswith('requeue-admin-project-rotation-'))

    def test_admin_project_detail_shows_healthy_queued_queue_state_summary(self):
        member = self.create_member_project('queued-summary-project')
        with self.app.app_context():
            ProjectService.enqueue_workflow_run(
                member['storage_key'],
                'queued-summary-project',
                'rotation',
                'queued-summary-job',
                'test-dxtonia',
            )

        class FakeJob:
            def get_status(self, refresh=False):
                return 'queued'

        with patch('app.services.project_service.create_redis_connection') as mock_connection, patch(
            'app.services.project_service.Job.fetch', return_value=FakeJob()
        ):
            mock_connection.return_value.close.return_value = None
            response = self.client.get(f"/admin/users/{member['id']}/projects/queued-summary-project")

        response_text = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Healthy queued', response_text)
        self.assertIn('A live queue record exists and the worker has not started this step yet.', response_text)
        self.assertIn('queued-summary-job', response_text)

    def test_admin_project_detail_shows_blocked_missing_queue_record_summary(self):
        member = self.create_member_project('blocked-summary-project')
        with self.app.app_context():
            ProjectService.enqueue_workflow_run(
                member['storage_key'],
                'blocked-summary-project',
                'rotation',
                'blocked-summary-job',
                'test-dxtonia',
            )

        with patch('app.services.project_service.create_redis_connection') as mock_connection, patch(
            'app.services.project_service.Job.fetch', side_effect=NoSuchJobError
        ):
            mock_connection.return_value.close.return_value = None
            response = self.client.get(f"/admin/users/{member['id']}/projects/blocked-summary-project")

        response_text = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Blocked by stale workflow state', response_text)
        self.assertIn('The project still shows an active run, but the queue record is missing.', response_text)
        self.assertIn('Clear the stale run first. After the project is clear, requeue the step if work should resume.', response_text)

    def test_failed_workflow_finish_emits_structured_log_with_duration(self):
        self.create_project('logged-failure')
        with self.app.app_context():
            ProjectService.enqueue_workflow_run('user_1', 'logged-failure', 'rotation', 'job-fail-1', 'test-dxtonia')
            ProjectService.mark_workflow_run_started('user_1', 'logged-failure', 'rotation', job_id='job-fail-1', worker_name='worker-1')

            with patch.object(self.app.logger, 'warning') as mock_warning:
                ProjectService.finish_workflow_run(
                    'user_1',
                    'logged-failure',
                    'rotation',
                    'failed',
                    errors=['boom'],
                    error_details=[{'message': 'boom', 'category': 'system', 'next_action': 'Retry'}],
                    job_id='job-fail-1',
                )

        events = self.extract_logged_events(mock_warning)
        finish_event = next((event for event in events if event.get('event') == 'workflow_finished'), None)
        self.assertIsNotNone(finish_event)
        if finish_event is None:
            self.fail('Expected workflow_finished log event')
        self.assertEqual(finish_event['project'], 'logged-failure')
        self.assertEqual(finish_event['step'], 'rotation')
        self.assertEqual(finish_event['status'], 'failed')
        self.assertEqual(finish_event['job_id'], 'job-fail-1')
        self.assertEqual(finish_event['error_category'], 'system')
        self.assertGreaterEqual(finish_event.get('duration_seconds', 0), 0)

    def test_failed_workflow_finish_reports_to_monitoring_when_enabled(self):
        self.create_project('sentry-failure')
        self.app.config['SENTRY_ENABLED'] = True

        with self.app.app_context(), patch('app.services.project_service.monitoring.capture_message_with_context') as mock_capture:
            ProjectService.enqueue_workflow_run('user_1', 'sentry-failure', 'rotation', 'sentry-job-1', 'test-dxtonia')
            ProjectService.mark_workflow_run_started('user_1', 'sentry-failure', 'rotation', job_id='sentry-job-1', worker_name='worker-1')
            ProjectService.finish_workflow_run(
                'user_1',
                'sentry-failure',
                'rotation',
                'failed',
                errors=['boom'],
                error_details=[{'message': 'boom', 'category': 'system', 'next_action': 'Retry'}],
                job_id='sentry-job-1',
            )

        self.assertTrue(mock_capture.called)
        _, kwargs = mock_capture.call_args
        self.assertEqual(kwargs['tags']['project'], 'sentry-failure')
        self.assertEqual(kwargs['tags']['step'], 'rotation')
        self.assertEqual(kwargs['tags']['job_id'], 'sentry-job-1')

    def test_admin_cancel_emits_structured_operational_log(self):
        member = self.create_member_project('logged-cancel-project')
        with self.app.app_context():
            ProjectService.enqueue_workflow_run(
                member['storage_key'],
                'logged-cancel-project',
                'rotation',
                'logged-cancel-job',
                'test-dxtonia',
            )

        class FakeJob:
            def get_status(self):
                return 'queued'

            def cancel(self):
                return None

        with patch('app.routes.Job.fetch', return_value=FakeJob()), patch.object(self.app.logger, 'info') as mock_info:
            response = self.client.post(
                f"/admin/users/{member['id']}/projects/logged-cancel-project/workflow/cancel",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        events = self.extract_logged_events(mock_info)
        admin_event = next((event for event in events if event.get('event') == 'admin_cancel_job'), None)
        self.assertIsNotNone(admin_event)
        if admin_event is None:
            self.fail('Expected admin_cancel_job log event')
        self.assertEqual(admin_event['project'], 'logged-cancel-project')
        self.assertEqual(admin_event['step'], 'rotation')
        self.assertEqual(admin_event['admin_email'], 'admin@example.com')

    def test_admin_recovery_actions_add_monitoring_breadcrumbs(self):
        member = self.create_member_project('breadcrumb-project')
        with self.app.app_context():
            ProjectService.enqueue_workflow_run(
                member['storage_key'],
                'breadcrumb-project',
                'rotation',
                'breadcrumb-job',
                'test-dxtonia',
            )

        class FakeJob:
            def get_status(self):
                return 'queued'

            def cancel(self):
                return None

        self.app.config['SENTRY_ENABLED'] = True
        with patch('app.routes.Job.fetch', return_value=FakeJob()), patch(
            'app.services.project_service.monitoring.add_breadcrumb'
        ) as mock_breadcrumb:
            response = self.client.post(
                f"/admin/users/{member['id']}/projects/breadcrumb-project/workflow/cancel",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(mock_breadcrumb.called)
        _, kwargs = mock_breadcrumb.call_args
        self.assertEqual(kwargs['category'], 'admin.workflow')
        self.assertEqual(kwargs['message'], 'admin_cancel_job')
        self.assertEqual(kwargs['data']['project'], 'breadcrumb-project')

    def test_admin_clear_stale_emits_structured_operational_log(self):
        member = self.create_member_project('logged-stale-project')
        with self.app.app_context():
            ProjectService.enqueue_workflow_run(
                member['storage_key'],
                'logged-stale-project',
                'rotation',
                'logged-stale-job',
                'test-dxtonia',
            )

        with patch('app.services.project_service.create_redis_connection') as mock_connection, patch(
            'app.services.project_service.Job.fetch', side_effect=NoSuchJobError
        ), patch.object(self.app.logger, 'info') as mock_info:
            mock_connection.return_value.close.return_value = None
            response = self.client.post(
                f"/admin/users/{member['id']}/projects/logged-stale-project/workflow/clear-stale",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        events = self.extract_logged_events(mock_info)
        admin_event = next((event for event in events if event.get('event') == 'admin_clear_stale_run'), None)
        self.assertIsNotNone(admin_event)
        if admin_event is None:
            self.fail('Expected admin_clear_stale_run log event')
        self.assertEqual(admin_event['project'], 'logged-stale-project')
        self.assertEqual(admin_event['step'], 'rotation')

    def test_admin_requeue_emits_structured_operational_log(self):
        member = self.create_member_project('logged-requeue-project')
        with self.app.app_context():
            ProjectService.finish_workflow_run(
                member['storage_key'],
                'logged-requeue-project',
                'rotation',
                'failed',
                errors=['failed once'],
                error_details=[{'message': 'failed once', 'category': 'system', 'next_action': 'Retry'}],
                job_id='logged-old-job',
            )

        class FakeEnqueuedJob:
            id = 'logged-new-job'

        class FakeQueue:
            def enqueue(self, *args, **kwargs):
                return FakeEnqueuedJob()

        with patch('app.queue.get_queue', return_value=FakeQueue()), patch.object(self.app.logger, 'info') as mock_info:
            response = self.client.post(
                f"/admin/users/{member['id']}/projects/logged-requeue-project/workflow/requeue",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        events = self.extract_logged_events(mock_info)
        admin_event = next((event for event in events if event.get('event') == 'admin_requeue_step'), None)
        self.assertIsNotNone(admin_event)
        if admin_event is None:
            self.fail('Expected admin_requeue_step log event')
        self.assertEqual(admin_event['project'], 'logged-requeue-project')
        self.assertEqual(admin_event['step'], 'rotation')
        self.assertEqual(admin_event['admin_email'], 'admin@example.com')

    def test_admin_operational_alerts_emit_once_until_cooldown_expires(self):
        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')

        self.login_user('admin@example.com', 'Password1')
        self.app.config.update(
            SENTRY_ENABLED=True,
            OPERATIONAL_ALERT_QUEUE_DEPTH_WARNING=1,
            OPERATIONAL_ALERT_QUEUE_DEPTH_CRITICAL=10,
            OPERATIONAL_ALERT_NOTIFICATION_COOLDOWN_SECONDS=60 * 60,
        )

        class FakeQueue:
            count = 2

        with patch('app.queue.get_queue', return_value=FakeQueue()), patch(
            'app.routes.monitoring.capture_message_with_context'
        ) as mock_capture, patch.object(self.app.logger, 'warning') as mock_warning:
            first_response = self.client.get('/admin')
            second_response = self.client.get('/admin')

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(mock_capture.call_count, 1)
        alert_events = [event for event in self.extract_logged_events(mock_warning) if event.get('event') == 'admin_operational_alert']
        self.assertEqual(len(alert_events), 1)
        self.assertEqual(alert_events[0]['alert_type'], 'queue_backlog')

        self.app.config['OPERATIONAL_ALERT_NOTIFICATION_COOLDOWN_SECONDS'] = 0
        with patch('app.queue.get_queue', return_value=FakeQueue()), patch(
            'app.routes.monitoring.capture_message_with_context'
        ) as mock_capture_again:
            response = self.client.get('/admin')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_capture_again.call_count, 1)

    def test_run_history_is_compacted_into_workflow_summary(self):
        self.create_project('retained-history')

        with self.app.app_context():
            for index in range(5):
                job_id = f'retention-job-{index + 1}'
                ProjectService.enqueue_workflow_run('user_1', 'retained-history', 'rotation', job_id, 'test-dxtonia')
                ProjectService.mark_workflow_run_started('user_1', 'retained-history', 'rotation', job_id=job_id, worker_name='worker-1')
                status = 'failed' if index % 2 == 0 else 'completed'
                ProjectService.finish_workflow_run(
                    'user_1',
                    'retained-history',
                    'rotation',
                    status,
                    errors=['boom'] if status == 'failed' else [],
                    error_details=[{'message': 'boom', 'category': 'system', 'next_action': 'Retry'}] if status == 'failed' else [],
                    job_id=job_id,
                )

            state = ProjectService.load_workflow_state('user_1', 'retained-history')

        self.assertEqual(len(state['run_history']), 3)
        self.assertEqual(state['run_history'][-1]['job_id'], 'retention-job-5')
        self.assertEqual(state['workflow_summary']['archived_run_count'], 2)
        self.assertEqual(state['workflow_summary']['step_stats']['rotation']['status_counts']['failed'], 1)
        self.assertEqual(state['workflow_summary']['step_stats']['rotation']['status_counts']['completed'], 1)
        self.assertEqual(len(state['workflow_summary']['recent_failures']), 1)

    def test_project_summary_cache_reuses_and_invalidates_on_config_write(self):
        self.create_project('cached-project', 'first description')

        with self.app.app_context():
            with patch.object(
                ProjectService,
                '_build_project_state_summary_uncached',
                wraps=ProjectService._build_project_state_summary_uncached,
            ) as mock_build:
                first = ProjectService.list_project_summaries('user_1')
                second = ProjectService.list_project_summaries('user_1')

                self.assertEqual(mock_build.call_count, 1)
                self.assertEqual(first[0]['description'], 'first description')
                self.assertEqual(second[0]['description'], 'first description')

                project = ProjectService.get_project('user_1', 'cached-project')
                if project is None:
                    self.fail('Expected cached-project to exist')
                project['description'] = 'updated description'
                ProjectService.save_project_config('user_1', 'cached-project', project)

                third = ProjectService.list_project_summaries('user_1')

                self.assertEqual(mock_build.call_count, 2)
                self.assertEqual(third[0]['description'], 'updated description')

    def test_admin_project_detail_truncates_large_recent_logs(self):
        member = self.create_member_project('log-heavy-admin-project')

        with self.app.app_context():
            for index in range(260):
                ProjectService.append_log(member['storage_key'], 'log-heavy-admin-project', f'admin log line {index + 1}')

        self.login_user('admin@example.com', 'Password1')
        response = self.client.get(f'/admin/users/{member["id"]}/projects/log-heavy-admin-project')
        response_text = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('Showing the latest 200 log lines.', response_text)
        self.assertIn('60 older lines hidden', response_text)
        self.assertIn('admin log line 260', response_text)
        self.assertNotIn('admin log line 42', response_text)


if __name__ == '__main__':
    unittest.main()
