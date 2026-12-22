import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import create_app
from app.services.auth_service import AuthService
from scripts.backup_data import run_backup
from scripts.restore_data import run_restore


def build_test_config(base_dir):
    instance_dir = base_dir / 'instance'
    return type(
        'BackupTestConfig',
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
            'BACKUP_RETENTION_COUNT': 2,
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
            'HEALTHCHECK_REDIS_REQUIRED': False,
            'SENTRY_DSN': '',
            'SENTRY_ENVIRONMENT': 'test',
            'SENTRY_TRACES_SAMPLE_RATE': 0.0,
        },
    )


class BackupScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmpdir.name)
        self.app = create_app(build_test_config(self.base_dir))

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_run_backup_creates_manifest_and_copies_all_roots(self):
        with self.app.app_context():
            AuthService.create_user('user@example.com', 'Password1')

        uploads_dir = self.base_dir / 'uploads'
        outputs_dir = self.base_dir / 'outputs'
        instance_dir = self.base_dir / 'instance'
        (uploads_dir / 'raw-video.mp4').write_text('video-bytes', encoding='utf-8')
        (outputs_dir / 'user_1' / 'project-a').mkdir(parents=True, exist_ok=True)
        (outputs_dir / 'user_1' / 'project-a' / 'results.csv').write_text('col\nvalue\n', encoding='utf-8')
        (instance_dir / 'extra.json').write_text('{"ok": true}\n', encoding='utf-8')

        with self.app.app_context():
            with patch('scripts.backup_data.utc_timestamp', return_value='20260330T170000Z'):
                report = run_backup(self.app.config)

        backup_dir = Path(report['backup_dir'])
        manifest_path = Path(report['manifest_path'])
        self.assertTrue(backup_dir.is_dir())
        self.assertTrue(manifest_path.is_file())
        self.assertTrue((backup_dir / 'uploads' / 'raw-video.mp4').is_file())
        self.assertTrue((backup_dir / 'outputs' / 'user_1' / 'project-a' / 'results.csv').is_file())
        self.assertTrue((backup_dir / 'instance' / 'extra.json').is_file())
        self.assertTrue((backup_dir / 'database' / 'dxtonia.sqlite3').is_file())

        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        copied_names = {item['name'] for item in manifest['copied_items']}
        self.assertEqual(manifest['backup_name'], 'dxtonia-backup-20260330T170000Z')
        self.assertEqual(manifest['retention_count'], 2)
        self.assertEqual(copied_names, {'database', 'instance', 'uploads', 'outputs'})

        with sqlite3.connect(backup_dir / 'database' / 'dxtonia.sqlite3') as connection:
            user_count = connection.execute('SELECT COUNT(*) FROM users').fetchone()[0]
        self.assertEqual(user_count, 1)

    def test_run_backup_prunes_older_backups_beyond_retention_limit(self):
        backup_root = self.base_dir / 'backups'
        backup_root.mkdir(parents=True, exist_ok=True)
        for name in ('dxtonia-backup-20260330T010000Z', 'dxtonia-backup-20260330T020000Z'):
            path = backup_root / name
            path.mkdir(parents=True, exist_ok=True)
            (path / 'manifest.json').write_text('{}\n', encoding='utf-8')

        with self.app.app_context():
            with patch('scripts.backup_data.utc_timestamp', return_value='20260330T030000Z'):
                report = run_backup(self.app.config)

        remaining = sorted(path.name for path in backup_root.iterdir() if path.is_dir())
        self.assertEqual(
            remaining,
            ['dxtonia-backup-20260330T020000Z', 'dxtonia-backup-20260330T030000Z'],
        )
        self.assertEqual(report['pruned_backups'], ['dxtonia-backup-20260330T010000Z'])

    def test_run_restore_replaces_live_data_from_backup(self):
        with self.app.app_context():
            AuthService.create_user('user@example.com', 'Password1')
            with patch('scripts.backup_data.utc_timestamp', return_value='20260330T170000Z'):
                backup_report = run_backup(self.app.config)

        uploads_file = self.base_dir / 'uploads' / 'live.txt'
        outputs_file = self.base_dir / 'outputs' / 'live.txt'
        instance_file = self.base_dir / 'instance' / 'live.json'
        uploads_file.write_text('current upload', encoding='utf-8')
        outputs_file.write_text('current output', encoding='utf-8')
        instance_file.write_text('{"state":"current"}\n', encoding='utf-8')

        with sqlite3.connect(self.base_dir / 'instance' / 'dxtonia.sqlite3') as connection:
            connection.execute("DELETE FROM users")
            connection.commit()

        with self.app.app_context():
            restore_report = run_restore(
                self.app.config,
                backup_dir=Path(backup_report['backup_dir']),
                force=True,
            )

        self.assertFalse(restore_report['dry_run'])
        self.assertFalse(uploads_file.exists())
        self.assertFalse(outputs_file.exists())
        self.assertFalse(instance_file.exists())
        with sqlite3.connect(self.base_dir / 'instance' / 'dxtonia.sqlite3') as connection:
            user_count = connection.execute('SELECT COUNT(*) FROM users').fetchone()[0]
        self.assertEqual(user_count, 1)

    def test_run_restore_dry_run_reports_actions_without_overwriting(self):
        with self.app.app_context():
            with patch('scripts.backup_data.utc_timestamp', return_value='20260330T170000Z'):
                backup_report = run_backup(self.app.config)

        uploads_file = self.base_dir / 'uploads' / 'keep.txt'
        uploads_file.write_text('keep me', encoding='utf-8')

        with self.app.app_context():
            report = run_restore(
                self.app.config,
                backup_dir=Path(backup_report['backup_dir']),
                dry_run=True,
            )

        self.assertTrue(report['dry_run'])
        self.assertTrue(report['planned_items'])
        self.assertEqual(uploads_file.read_text(encoding='utf-8'), 'keep me')

    def test_run_restore_requires_force_for_real_restore(self):
        with self.app.app_context():
            with patch('scripts.backup_data.utc_timestamp', return_value='20260330T170000Z'):
                backup_report = run_backup(self.app.config)

        with self.app.app_context():
            with self.assertRaisesRegex(ValueError, 'force=True'):
                run_restore(
                    self.app.config,
                    backup_dir=Path(backup_report['backup_dir']),
                )

    def test_run_restore_uses_resolved_backup_dir_not_manifest_location(self):
        with self.app.app_context():
            AuthService.create_user('user@example.com', 'Password1')
            with patch('scripts.backup_data.utc_timestamp', return_value='20260330T170000Z'):
                backup_report = run_backup(self.app.config)

        original_dir = Path(backup_report['backup_dir'])
        moved_dir = self.base_dir / 'relocated' / original_dir.name
        moved_dir.parent.mkdir(parents=True, exist_ok=True)
        original_dir.rename(moved_dir)

        # The manifest still records the stale original location.
        manifest = json.loads((moved_dir / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(Path(manifest['backup_dir']), original_dir)
        self.assertFalse(original_dir.exists())

        with self.app.app_context():
            report = run_restore(
                self.app.config,
                backup_dir=moved_dir,
                force=True,
            )

        self.assertFalse(report['dry_run'])
        self.assertEqual(report['backup_dir'], str(moved_dir.resolve()))
        for item in report['restored_items']:
            self.assertTrue(
                Path(item['source']).is_relative_to(moved_dir.resolve()),
                f"restore source escaped the resolved backup dir: {item['source']}",
            )

    def test_run_backup_manifest_failure_preserves_older_backups(self):
        backup_root = self.base_dir / 'backups'
        old_backup = backup_root / 'dxtonia-backup-20260330T010000Z'
        old_backup.mkdir(parents=True, exist_ok=True)
        (old_backup / 'manifest.json').write_text('{}\n', encoding='utf-8')

        with self.app.app_context():
            with patch('scripts.backup_data.utc_timestamp', return_value='20260330T030000Z'):
                with patch.object(Path, 'write_text', side_effect=OSError('disk full')):
                    with self.assertRaisesRegex(OSError, 'disk full'):
                        run_backup(self.app.config)

        remaining = sorted(path.name for path in backup_root.iterdir() if path.is_dir())
        self.assertEqual(remaining, ['dxtonia-backup-20260330T010000Z'])

    def test_run_restore_accepts_backup_root_and_uses_latest_backup(self):
        with self.app.app_context():
            with patch('scripts.backup_data.utc_timestamp', return_value='20260330T170000Z'):
                first_report = run_backup(self.app.config)
            with patch('scripts.backup_data.utc_timestamp', return_value='20260330T180000Z'):
                second_report = run_backup(self.app.config)

        with self.app.app_context():
            report = run_restore(
                self.app.config,
                backup_dir=self.base_dir / 'backups',
                dry_run=True,
            )

        self.assertTrue(report['dry_run'])
        self.assertEqual(report['backup_dir'], str(Path(second_report['backup_dir']).resolve()))
        self.assertNotEqual(report['backup_dir'], str(Path(first_report['backup_dir']).resolve()))
