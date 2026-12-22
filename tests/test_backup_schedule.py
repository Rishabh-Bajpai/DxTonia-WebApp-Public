import tempfile
import unittest
from pathlib import Path

from app import create_app
from scripts.backup_schedule import (
    build_cron_entry,
    build_schedule_summary,
    build_systemd_service,
    build_systemd_timer,
)


def build_test_config(base_dir):
    instance_dir = base_dir / 'instance'
    return type(
        'BackupScheduleConfig',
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
            'BACKUP_SCHEDULE_ENABLED': True,
            'BACKUP_SCHEDULE_HOUR': 3,
            'BACKUP_SCHEDULE_MINUTE': 15,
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


class BackupScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmpdir.name)
        self.app = create_app(build_test_config(self.base_dir))

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_schedule_summary_uses_configured_daily_time(self):
        with self.app.app_context():
            summary = build_schedule_summary(self.app.config)

        self.assertTrue(summary['enabled'])
        self.assertEqual(summary['time_label'], '03:15')

    def test_cron_entry_defaults_to_direct_python_without_conda(self):
        with self.app.app_context():
            cron_entry = build_cron_entry(self.app.config)

        self.assertIn('15 3 * * *', cron_entry)
        self.assertNotIn('conda activate', cron_entry)
        self.assertIn('scripts/backup_data.py', cron_entry)
        self.assertIn('.run/backup-schedule.log', cron_entry)

    def test_cron_entry_renders_daily_backup_command(self):
        with self.app.app_context():
            cron_entry = build_cron_entry(self.app.config, conda_env='dxtonia', python_bin='python')

        self.assertIn('15 3 * * *', cron_entry)
        self.assertIn('conda activate "dxtonia"', cron_entry)
        self.assertIn('python scripts/backup_data.py', cron_entry)
        self.assertIn('.run/backup-schedule.log', cron_entry)

    def test_systemd_units_render_expected_schedule(self):
        with self.app.app_context():
            service_unit = build_systemd_service(self.app.config, conda_env='dxtonia', python_bin='python')
            timer_unit = build_systemd_timer(self.app.config)

        self.assertIn('Description=DxTonia scheduled backup', service_unit)
        self.assertIn('python scripts/backup_data.py', service_unit)
        self.assertIn('OnCalendar=*-*-* 03:15:00', timer_unit)
        self.assertIn('Persistent=true', timer_unit)


if __name__ == '__main__':
    unittest.main()
