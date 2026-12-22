import re
import tempfile
import unittest
from pathlib import Path

from app import create_app
from app.extensions import db
from app.models import User
from app.services.auth_service import AuthService


def build_security_test_config(base_dir):
    instance_dir = base_dir / 'instance'
    return type(
        'SecurityTestConfig',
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
            'CSRF_ENABLED': True,
            'SESSION_COOKIE_SECURE': True,
            'SESSION_COOKIE_HTTPONLY': True,
            'SESSION_COOKIE_SAMESITE': 'Lax',
            'PERMANENT_SESSION_LIFETIME': 12 * 60 * 60,
            'ENABLE_SECURITY_HEADERS': True,
            'SECURITY_HEADERS_HSTS_ENABLED': True,
            'CORS_ALLOWED_ORIGINS': (),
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
            'HEALTHCHECK_REDIS_REQUIRED': False,
            'SENTRY_DSN': '',
            'SENTRY_ENVIRONMENT': 'test',
            'SENTRY_TRACES_SAMPLE_RATE': 0.0,
        },
    )


class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmpdir.name)
        self.app = create_app(build_security_test_config(self.base_dir))
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmpdir.cleanup()

    def _extract_csrf_token(self, response_text):
        match = re.search(r'name="csrf_token" value="([^"]+)"', response_text)
        self.assertIsNotNone(match)
        return match.group(1) if match else ''

    def test_login_requires_csrf_token(self):
        response = self.client.post('/login', data={'email': 'nobody@example.com', 'password': 'Password1'})
        self.assertEqual(response.status_code, 400)
        self.assertIn(b'CSRF validation failed.', response.data)

    def test_login_accepts_valid_csrf_token_and_sets_secure_cookie_flags(self):
        response = self.client.get('/login')
        token = self._extract_csrf_token(response.get_data(as_text=True))

        register_response = self.client.post(
            '/register',
            data={
                'email': 'user@example.com',
                'password': 'Password1',
                'confirm_password': 'Password1',
                'csrf_token': token,
            },
            follow_redirects=False,
        )

        self.assertEqual(register_response.status_code, 302)
        set_cookie = register_response.headers.get('Set-Cookie', '')
        self.assertIn('Secure', set_cookie)
        self.assertIn('HttpOnly', set_cookie)
        self.assertIn('SameSite=Lax', set_cookie)

    def test_security_headers_are_applied(self):
        response = self.client.get('/login')
        html = response.get_data(as_text=True)
        nonce_match = re.search(r"script-src 'self' 'nonce-([^']+)' https://cdn\.jsdelivr\.net", response.headers.get('Content-Security-Policy', ''))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get('X-Content-Type-Options'), 'nosniff')
        self.assertEqual(response.headers.get('X-Frame-Options'), 'SAMEORIGIN')
        self.assertEqual(response.headers.get('Referrer-Policy'), 'strict-origin-when-cross-origin')
        self.assertEqual(response.headers.get('Cross-Origin-Opener-Policy'), 'same-origin')
        self.assertEqual(response.headers.get('Cross-Origin-Resource-Policy'), 'same-origin')
        self.assertIn("default-src 'self'", response.headers.get('Content-Security-Policy', ''))
        self.assertIsNotNone(nonce_match)
        self.assertIn(f'nonce="{nonce_match.group(1)}"', html)
        self.assertEqual(response.headers.get('Strict-Transport-Security'), 'max-age=31536000; includeSubDomains')

    def test_manage_videos_page_renders_nonce_for_inline_upload_script(self):
        with self.app.app_context():
            AuthService.create_user('user@example.com', 'Password1')

        login_page = self.client.get('/login')
        token = self._extract_csrf_token(login_page.get_data(as_text=True))
        self.client.post(
            '/login',
            data={'email': 'user@example.com', 'password': 'Password1', 'csrf_token': token},
            follow_redirects=False,
        )

        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)

        create_token = self._extract_csrf_token(response.get_data(as_text=True))
        self.client.post(
            '/create_project',
            data={'name': 'nonce-project', 'description': 'Nonce test', 'csrf_token': create_token},
            follow_redirects=False,
        )

        manage_response = self.client.get('/project/nonce-project/manage')
        html = manage_response.get_data(as_text=True)
        self.assertEqual(manage_response.status_code, 200)
        self.assertIn('uploadForm.requestSubmit()', html)
        self.assertRegex(html, r'<script nonce="[^"]+">')

    def test_manage_videos_page_distinguishes_upstream_413_errors(self):
        with self.app.app_context():
            AuthService.create_user('user@example.com', 'Password1')

        login_page = self.client.get('/login')
        token = self._extract_csrf_token(login_page.get_data(as_text=True))
        self.client.post(
            '/login',
            data={'email': 'user@example.com', 'password': 'Password1', 'csrf_token': token},
            follow_redirects=False,
        )

        create_page = self.client.get('/')
        create_token = self._extract_csrf_token(create_page.get_data(as_text=True))
        self.client.post(
            '/create_project',
            data={'name': 'upstream-413-project', 'description': 'Upstream 413 test', 'csrf_token': create_token},
            follow_redirects=False,
        )

        manage_response = self.client.get('/project/upstream-413-project/manage')
        html = manage_response.get_data(as_text=True)
        self.assertEqual(manage_response.status_code, 200)
        self.assertIn('X-DxTonia-Error-Origin', html)
        self.assertIn('The upload was rejected before it reached the app.', html)

    def test_cors_is_not_enabled_by_default(self):
        response = self.client.get('/login', headers={'Origin': 'https://evil.example'})

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.headers.get('Access-Control-Allow-Origin'))
        self.assertIsNone(response.headers.get('Access-Control-Allow-Credentials'))

    def test_cors_allows_only_exact_configured_origin(self):
        self.app.config['CORS_ALLOWED_ORIGINS'] = ('https://staging.example.com',)

        allowed_response = self.client.get('/login', headers={'Origin': 'https://staging.example.com'})
        blocked_response = self.client.get('/login', headers={'Origin': 'https://other.example.com'})

        self.assertEqual(allowed_response.headers.get('Access-Control-Allow-Origin'), 'https://staging.example.com')
        self.assertEqual(allowed_response.headers.get('Access-Control-Allow-Credentials'), 'true')
        self.assertIn('Origin', allowed_response.headers.get('Vary', ''))
        self.assertIsNone(blocked_response.headers.get('Access-Control-Allow-Origin'))

    def test_configured_admin_email_does_not_auto_grant_by_default(self):
        with self.app.app_context():
            user = AuthService.create_user('admin@example.com', 'Password1')

        self.assertFalse(user['is_admin'])

    def test_configured_admin_email_auto_grants_when_enabled(self):
        self.app.config['ADMIN_EMAIL_AUTO_GRANT'] = True
        with self.app.app_context():
            user = AuthService.create_user('admin@example.com', 'Password1')

        self.assertTrue(user['is_admin'])

    def test_path_traversal_project_name_is_rejected(self):
        from app.services.project_service import ProjectService

        with self.app.app_context():
            user = AuthService.create_user('user@example.com', 'Password1')
            with self.assertRaises(ValueError):
                ProjectService.get_project_path(user['storage_key'], '..')
            with self.assertRaises(ValueError):
                ProjectService.delete_project(user['storage_key'], '..')

    def test_login_blocks_external_next_redirect(self):
        with self.app.app_context():
            AuthService.create_user('user@example.com', 'Password1')

        for bad_next in ('https://evil.example/phish', '//evil.example/phish'):
            login_page = self.client.get('/login')
            token = self._extract_csrf_token(login_page.get_data(as_text=True))
            response = self.client.post(
                f'/login?next={bad_next}',
                data={'email': 'user@example.com', 'password': 'Password1', 'csrf_token': token},
                follow_redirects=False,
            )
            self.assertEqual(response.status_code, 302)
            self.assertNotIn('evil.example', response.headers.get('Location', ''))

    def test_csp_nonce_is_fresh_per_request(self):
        import re

        first = self.client.get('/login').headers.get('Content-Security-Policy', '')
        second = self.client.get('/login').headers.get('Content-Security-Policy', '')
        nonce1 = re.search(r"'nonce-([^']+)'", first)
        nonce2 = re.search(r"'nonce-([^']+)'", second)
        self.assertIsNotNone(nonce1)
        self.assertIsNotNone(nonce2)
        self.assertNotEqual(nonce1.group(1), nonce2.group(1))

    def test_json_413_error_returns_json_with_app_origin_header(self):
        with self.app.test_request_context('/project/demo/uploads/u/chunk', method='POST', headers={'X-Requested-With': 'XMLHttpRequest'}):
            from werkzeug.exceptions import RequestEntityTooLarge
            from app.routes import request_entity_too_large

            response = request_entity_too_large(RequestEntityTooLarge())
            self.assertEqual(response.status_code, 413)
            self.assertEqual(response.headers.get('X-DxTonia-Error-Origin'), 'app')
            self.assertFalse(response.get_json()['success'])

    def test_self_registration_cannot_mint_admin_when_auto_grant_disabled(self):
        self.app.config['ADMIN_EMAIL_AUTO_GRANT'] = False

        with self.app.app_context():
            user = AuthService.create_user('admin@example.com', 'Password1')
            self.assertFalse(user['is_admin'])

            AuthService.authenticate('admin@example.com', 'Password1')
            refreshed = AuthService.get_user_by_email('admin@example.com')

        self.assertFalse(refreshed['is_admin'])

    def test_provisioned_admin_keeps_flag_when_auto_grant_disabled(self):
        self.app.config['ADMIN_EMAIL_AUTO_GRANT'] = False

        with self.app.app_context():
            AuthService.create_user('admin@example.com', 'Password1')
            provisioned = db.session.execute(
                db.select(User).where(User.email == 'admin@example.com')
            ).scalar_one()
            provisioned.is_admin = True
            db.session.commit()

            AuthService.authenticate('admin@example.com', 'Password1')
            refreshed = AuthService.get_user_by_email('admin@example.com')

        self.assertTrue(refreshed['is_admin'])

    def test_session_tokens_are_stored_hashed(self):
        from app.models import UserSession

        with self.app.app_context():
            user = AuthService.create_user('user@example.com', 'Password1')
            raw_token = AuthService.create_session(user['id'])
            record = db.session.execute(
                db.select(UserSession).where(UserSession.user_id == user['id'])
            ).scalar_one()

            self.assertNotEqual(record.session_token, raw_token)
            self.assertEqual(len(record.session_token), 64)
            self.assertTrue(AuthService.validate_session(user['id'], raw_token))
            self.assertTrue(AuthService.revoke_session(raw_token))
            self.assertFalse(AuthService.validate_session(user['id'], raw_token))


if __name__ == '__main__':
    unittest.main()
