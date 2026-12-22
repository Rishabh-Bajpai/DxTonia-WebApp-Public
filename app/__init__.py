import logging
import secrets
from flask import Flask
import os

from app.extensions import db
from app.monitoring import init_monitoring
from app.services.auth_service import AuthService

def create_app(config_class=None):
    app = Flask(__name__)
    
    # Configure logging
    logging.basicConfig(
        level=logging.INFO, # Root logger
        format='%(asctime)s %(levelname)s: %(message)s [in %(pathname)s:%(lineno)d]'
    )
    # Set application logger to DEBUG
    app.logger.setLevel(logging.DEBUG)
    
    # Silence noisy libraries
    logging.getLogger('matplotlib').setLevel(logging.WARNING)
    logging.getLogger('werkzeug').setLevel(logging.WARNING)
    logging.getLogger('PIL').setLevel(logging.WARNING)
    
    # Load default configuration
    if config_class:
        app.config.from_object(config_class)
    else:
        # Fallback default configuration
        app.config['SECRET_KEY'] = secrets.token_hex(32)
        app.config['UPLOAD_FOLDER'] = os.path.join(os.getcwd(), 'uploads')
        app.config['OUTPUT_FOLDER'] = os.path.join(os.getcwd(), 'outputs')
        app.config['INSTANCE_FOLDER'] = os.path.join(os.getcwd(), 'instance')
        app.config['DATABASE_PATH'] = os.path.join(app.config['INSTANCE_FOLDER'], 'dxtonia.sqlite3')
        app.config['SQLALCHEMY_DATABASE_URI'] = f"sqlite:///{app.config['DATABASE_PATH']}"
        app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
        app.config['CSRF_ENABLED'] = True
        app.config['SESSION_COOKIE_HTTPONLY'] = True
        app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
        app.config['SESSION_COOKIE_SECURE'] = False
        app.config['PERMANENT_SESSION_LIFETIME'] = 12 * 60 * 60
        app.config['ENABLE_SECURITY_HEADERS'] = True
        app.config['SECURITY_HEADERS_HSTS_ENABLED'] = False
        app.config['SECURITY_HEADERS_CSP'] = "default-src 'self'; script-src 'self' 'nonce-{nonce}' https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com data:; img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'self'; object-src 'none'; base-uri 'self'"
        app.config['CORS_ALLOWED_ORIGINS'] = ()
        app.config['REDIS_URL'] = 'redis://127.0.0.1:6379/0'
        app.config['RQ_QUEUE_NAME'] = 'dxtonia'
        app.config['RQ_JOB_TIMEOUT'] = 4 * 60 * 60
        app.config['RQ_RESULT_TTL'] = 60 * 60
        app.config['RQ_FAILURE_TTL'] = 24 * 60 * 60
        app.config['MAX_CONTENT_LENGTH'] = 8 * 1024 * 1024 * 1024 # 8GB max request size for uploads
        app.config['MAX_PROJECTS_PER_USER'] = 50
        app.config['MAX_TOTAL_STORAGE_BYTES_PER_USER'] = 20 * 1024 * 1024 * 1024
        app.config['MAX_UPLOAD_BYTES_PER_FILE'] = 4 * 1024 * 1024 * 1024
        app.config['STORAGE_CLEANUP_MIN_AGE_HOURS'] = 24
        app.config['BACKUP_ROOT'] = os.path.join(os.getcwd(), 'backups')
        app.config['BACKUP_RETENTION_COUNT'] = 7
        app.config['BACKUP_NAME_PREFIX'] = 'dxtonia-backup'
        app.config['BACKUP_ACTIVITY_LOG_PATH'] = os.path.join(app.config['INSTANCE_FOLDER'], 'admin-backup-activity.json')
        app.config['BACKUP_SCHEDULE_ENABLED'] = False
        app.config['BACKUP_SCHEDULE_HOUR'] = 2
        app.config['BACKUP_SCHEDULE_MINUTE'] = 0
        app.config['BACKUP_SCHEDULE_LOG_PATH'] = os.path.join(os.getcwd(), '.run', 'backup-schedule.log')
        app.config['BACKUP_SCHEDULE_MAX_AGE_SECONDS'] = 36 * 60 * 60
        app.config['ALLOWED_VIDEO_EXTENSIONS'] = ('mp4', 'mov', 'avi', 'm4v')
        app.config['PASSWORD_MIN_LENGTH'] = 8
        app.config['ACTIVE_SESSION_IDLE_TIMEOUT_SECONDS'] = 30 * 60
        app.config['ACTIVE_USER_ACTIVITY_WINDOW_SECONDS'] = 24 * 60 * 60
        app.config['RECENT_LOGIN_WINDOW_SECONDS'] = 24 * 60 * 60
        app.config['SESSION_ACTIVITY_TOUCH_INTERVAL_SECONDS'] = 60
        app.config['PROJECT_LOG_VIEW_MAX_LINES'] = 250
        app.config['ADMIN_PROJECT_LOG_VIEW_MAX_LINES'] = 200
        app.config['HOME_PROJECTS_PAGE_SIZE_OPTIONS'] = (6, 9, 12, 24)
        app.config['HOME_PROJECTS_DEFAULT_PAGE_SIZE'] = 6
        app.config['WORKFLOW_RUN_HISTORY_LIMIT'] = 50
        app.config['OPERATIONAL_ALERT_QUEUE_DEPTH_WARNING'] = 5
        app.config['OPERATIONAL_ALERT_QUEUE_DEPTH_CRITICAL'] = 10
        app.config['OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_WARNING_SECONDS'] = 15 * 60
        app.config['OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_CRITICAL_SECONDS'] = 30 * 60
        app.config['OPERATIONAL_ALERT_RECENT_FAILURE_WINDOW_SECONDS'] = 60 * 60
        app.config['OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_WARNING'] = 3
        app.config['OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_CRITICAL'] = 5
        app.config['OPERATIONAL_ALERT_NOTIFICATION_COOLDOWN_SECONDS'] = 15 * 60
        app.config['TRACKING_MIN_CONFIDENCE_THRESHOLD'] = 0.5
        app.config['TRACKING_MIN_VALID_KEYPOINTS'] = 20
        app.config['TRACKING_GAP_DETECTION_WINDOW'] = 10
        app.config['HOC_MODEL_DIR'] = os.path.join(os.getcwd(), 'models', 'HOCmodel')
        app.config['SEVERITY_MODEL_PATH'] = os.path.join(os.getcwd(), 'models', 'severity', 'model.pt')
        app.config['SEVERITY_PREDICTOR'] = ''
        app.config['OPENPOSE_SEARCH_DIRS'] = (
            os.path.join(os.getcwd(), 'openpose_src', 'openpose'),
            os.path.join(os.getcwd(), 'openpose'),
        )
        app.config['EXIFTOOL_PATH'] = ''
        app.config['FFMPEG_PATH'] = ''
        app.config['ADMIN_EMAILS'] = ()
        app.config['ADMIN_EMAIL_AUTO_GRANT'] = False
        app.config['HEALTHCHECK_REDIS_REQUIRED'] = False
        app.config['SENTRY_DSN'] = ''
        app.config['SENTRY_ENVIRONMENT'] = 'development'
        app.config['SENTRY_TRACES_SAMPLE_RATE'] = 0.0

    app.config.setdefault('SQLALCHEMY_DATABASE_URI', f"sqlite:///{app.config['DATABASE_PATH']}")
    app.config.setdefault('SQLALCHEMY_TRACK_MODIFICATIONS', False)
    app.config.setdefault('CSRF_ENABLED', not app.config.get('TESTING', False))
    app.config.setdefault('SESSION_COOKIE_HTTPONLY', True)
    app.config.setdefault('SESSION_COOKIE_SAMESITE', 'Lax')
    app.config.setdefault('SESSION_COOKIE_SECURE', False)
    app.config.setdefault('PERMANENT_SESSION_LIFETIME', 12 * 60 * 60)
    app.config.setdefault('ENABLE_SECURITY_HEADERS', True)
    app.config.setdefault('SECURITY_HEADERS_HSTS_ENABLED', False)
    app.config.setdefault('SECURITY_HEADERS_CSP', "default-src 'self'; script-src 'self' 'nonce-{nonce}' https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com data:; img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'self'; object-src 'none'; base-uri 'self'")
    app.config.setdefault('CORS_ALLOWED_ORIGINS', ())
    app.config.setdefault('ACTIVE_SESSION_IDLE_TIMEOUT_SECONDS', 30 * 60)
    app.config.setdefault('ACTIVE_USER_ACTIVITY_WINDOW_SECONDS', 24 * 60 * 60)
    app.config.setdefault('RECENT_LOGIN_WINDOW_SECONDS', 24 * 60 * 60)
    app.config.setdefault('SESSION_ACTIVITY_TOUCH_INTERVAL_SECONDS', 60)
    app.config.setdefault('BACKUP_ROOT', os.path.join(app.config.get('BASE_DIR', os.getcwd()), 'backups'))
    app.config.setdefault('BACKUP_RETENTION_COUNT', 7)
    app.config.setdefault('BACKUP_NAME_PREFIX', 'dxtonia-backup')
    app.config.setdefault('BACKUP_ACTIVITY_LOG_PATH', os.path.join(app.config['INSTANCE_FOLDER'], 'admin-backup-activity.json'))
    app.config.setdefault('BACKUP_SCHEDULE_ENABLED', False)
    app.config.setdefault('BACKUP_SCHEDULE_HOUR', 2)
    app.config.setdefault('BACKUP_SCHEDULE_MINUTE', 0)
    app.config.setdefault('BACKUP_SCHEDULE_LOG_PATH', os.path.join(app.config.get('BASE_DIR', os.getcwd()), '.run', 'backup-schedule.log'))
    app.config.setdefault('BACKUP_SCHEDULE_MAX_AGE_SECONDS', 36 * 60 * 60)
    app.config.setdefault('PROJECT_LOG_VIEW_MAX_LINES', 250)
    app.config.setdefault('ADMIN_PROJECT_LOG_VIEW_MAX_LINES', 200)
    app.config.setdefault('OPERATIONAL_ALERT_QUEUE_DEPTH_WARNING', 5)
    app.config.setdefault('OPERATIONAL_ALERT_QUEUE_DEPTH_CRITICAL', 10)
    app.config.setdefault('OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_WARNING_SECONDS', 15 * 60)
    app.config.setdefault('OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_CRITICAL_SECONDS', 30 * 60)
    app.config.setdefault('OPERATIONAL_ALERT_RECENT_FAILURE_WINDOW_SECONDS', 60 * 60)
    app.config.setdefault('OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_WARNING', 3)
    app.config.setdefault('OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_CRITICAL', 5)
    app.config.setdefault('OPERATIONAL_ALERT_NOTIFICATION_COOLDOWN_SECONDS', 15 * 60)
    app.config.setdefault('ADMIN_EMAIL_AUTO_GRANT', False)
    app.config.setdefault('SENTRY_DSN', '')
    app.config.setdefault('SENTRY_ENVIRONMENT', 'development')
    app.config.setdefault('SENTRY_TRACES_SAMPLE_RATE', 0.0)

    # Ensure directories exist
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    os.makedirs(app.config['OUTPUT_FOLDER'], exist_ok=True)
    os.makedirs(app.config['INSTANCE_FOLDER'], exist_ok=True)

    db.init_app(app)
    init_monitoring(app)

    with app.app_context():
        from app import models  # noqa: F401

        db.create_all()
        AuthService.init_db()

    from . import routes
    app.register_blueprint(routes.bp)

    return app
