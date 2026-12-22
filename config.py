import os
import secrets


def load_dotenv(dotenv_path=None):
    path = dotenv_path or os.path.join(os.path.abspath(os.path.dirname(__file__)), '.env')
    if not os.path.exists(path):
        return

    with open(path, 'r') as env_file:
        for raw_line in env_file:
            line = raw_line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue

            key, value = line.split('=', 1)
            key = key.strip()
            value = value.strip()

            if not key or key in os.environ:
                continue

            if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
                value = value[1:-1]

            os.environ[key] = value


load_dotenv()


def env_int(name, default):
    value = os.environ.get(name)
    if value in (None, ''):
        return default
    try:
        return int(value)
    except ValueError:
        return default


def env_float(name, default):
    value = os.environ.get(name)
    if value in (None, ''):
        return default
    try:
        return float(value)
    except ValueError:
        return default


def env_csv(name, default):
    value = os.environ.get(name)
    if value in (None, ''):
        return tuple(default)
    items = [item.strip() for item in value.split(',') if item.strip()]
    return tuple(items) if items else tuple(default)


def env_int_csv(name, default):
    values = []
    for item in env_csv(name, default):
        try:
            values.append(int(item))
        except ValueError:
            continue
    return tuple(values) if values else tuple(default)


def env_bool(name, default=False):
    value = os.environ.get(name)
    if value in (None, ''):
        return default
    return value.strip().lower() in {'1', 'true', 'yes', 'on'}


def env_value(names, default=None):
    for name in names:
        value = os.environ.get(name)
        if value not in (None, ''):
            return value
    return default


def env_path(names, default):
    value = env_value(names, default)
    return os.path.abspath(value) if value else default

class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY') or secrets.token_hex(32)
    BASE_DIR = env_path(('DXTONIA_BASE_DIR', 'BASE_DIR'), os.path.abspath(os.path.dirname(__file__)))
    UPLOAD_FOLDER = env_path(('DXTONIA_UPLOAD_FOLDER', 'UPLOAD_FOLDER'), os.path.join(BASE_DIR, 'uploads'))
    OUTPUT_FOLDER = env_path(('DXTONIA_OUTPUT_FOLDER', 'OUTPUT_FOLDER'), os.path.join(BASE_DIR, 'outputs'))
    MODELS_FOLDER = env_path(('DXTONIA_MODELS_FOLDER', 'MODELS_FOLDER'), os.path.join(BASE_DIR, 'models'))
    INSTANCE_FOLDER = env_path(('DXTONIA_INSTANCE_FOLDER', 'INSTANCE_FOLDER'), os.path.join(BASE_DIR, 'instance'))
    DATABASE_PATH = env_path(('DXTONIA_DATABASE_PATH', 'DATABASE_PATH'), os.path.join(INSTANCE_FOLDER, 'dxtonia.sqlite3'))
    _DATABASE_PATH_OVERRIDDEN = env_value(('DXTONIA_DATABASE_PATH', 'DATABASE_PATH')) not in (None, '')
    _SQLALCHEMY_DATABASE_URI_OVERRIDE = env_value(('DXTONIA_SQLALCHEMY_DATABASE_URI',), None)
    SQLALCHEMY_DATABASE_URI = (
        _SQLALCHEMY_DATABASE_URI_OVERRIDE
        or (f'sqlite:///{DATABASE_PATH}' if _DATABASE_PATH_OVERRIDDEN else env_value(('SQLALCHEMY_DATABASE_URI',), f'sqlite:///{DATABASE_PATH}'))
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    CSRF_ENABLED = env_bool('DXTONIA_CSRF_ENABLED', True)
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = os.environ.get('DXTONIA_SESSION_COOKIE_SAMESITE') or 'Lax'
    SESSION_COOKIE_SECURE = env_bool('DXTONIA_SESSION_COOKIE_SECURE', False)
    PERMANENT_SESSION_LIFETIME = env_int('DXTONIA_PERMANENT_SESSION_LIFETIME_SECONDS', 12 * 60 * 60)
    ENABLE_SECURITY_HEADERS = env_bool('DXTONIA_ENABLE_SECURITY_HEADERS', True)
    SECURITY_HEADERS_HSTS_ENABLED = env_bool('DXTONIA_SECURITY_HEADERS_HSTS_ENABLED', False)
    SECURITY_HEADERS_CSP = os.environ.get('DXTONIA_SECURITY_HEADERS_CSP') or "default-src 'self'; script-src 'self' 'nonce-{nonce}' https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com data:; img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'self'; object-src 'none'; base-uri 'self'"
    CORS_ALLOWED_ORIGINS = env_csv('DXTONIA_CORS_ALLOWED_ORIGINS', ())
    REDIS_URL = os.environ.get('DXTONIA_REDIS_URL') or 'redis://127.0.0.1:6379/0'
    RQ_QUEUE_NAME = os.environ.get('DXTONIA_RQ_QUEUE_NAME') or 'dxtonia'
    RQ_JOB_TIMEOUT = env_int('DXTONIA_RQ_JOB_TIMEOUT', 4 * 60 * 60)
    RQ_RESULT_TTL = env_int('DXTONIA_RQ_RESULT_TTL', 60 * 60)
    RQ_FAILURE_TTL = env_int('DXTONIA_RQ_FAILURE_TTL', 24 * 60 * 60)
    MAX_CONTENT_LENGTH = env_int('DXTONIA_MAX_CONTENT_LENGTH', 8 * 1024 * 1024 * 1024)
    MAX_PROJECTS_PER_USER = env_int('DXTONIA_MAX_PROJECTS_PER_USER', 50)
    MAX_TOTAL_STORAGE_BYTES_PER_USER = env_int('DXTONIA_MAX_TOTAL_STORAGE_BYTES_PER_USER', 20 * 1024 * 1024 * 1024)
    MAX_UPLOAD_BYTES_PER_FILE = env_int('DXTONIA_MAX_UPLOAD_BYTES_PER_FILE', 4 * 1024 * 1024 * 1024)
    STORAGE_CLEANUP_MIN_AGE_HOURS = env_int('DXTONIA_STORAGE_CLEANUP_MIN_AGE_HOURS', 24)
    BACKUP_ROOT = env_path(('DXTONIA_BACKUP_ROOT',), os.path.join(BASE_DIR, 'backups'))
    BACKUP_RETENTION_COUNT = env_int('DXTONIA_BACKUP_RETENTION_COUNT', 7)
    BACKUP_NAME_PREFIX = os.environ.get('DXTONIA_BACKUP_NAME_PREFIX') or 'dxtonia-backup'
    BACKUP_ACTIVITY_LOG_PATH = os.environ.get('DXTONIA_BACKUP_ACTIVITY_LOG_PATH') or os.path.join(INSTANCE_FOLDER, 'admin-backup-activity.json')
    BACKUP_SCHEDULE_ENABLED = env_bool('DXTONIA_BACKUP_SCHEDULE_ENABLED', False)
    BACKUP_SCHEDULE_HOUR = env_int('DXTONIA_BACKUP_SCHEDULE_HOUR', 2)
    BACKUP_SCHEDULE_MINUTE = env_int('DXTONIA_BACKUP_SCHEDULE_MINUTE', 0)
    BACKUP_SCHEDULE_LOG_PATH = os.environ.get('DXTONIA_BACKUP_SCHEDULE_LOG_PATH') or os.path.join(BASE_DIR, '.run', 'backup-schedule.log')
    BACKUP_SCHEDULE_MAX_AGE_SECONDS = env_int('DXTONIA_BACKUP_SCHEDULE_MAX_AGE_SECONDS', 36 * 60 * 60)
    ALLOWED_VIDEO_EXTENSIONS = tuple(ext.lower().lstrip('.') for ext in env_csv('DXTONIA_ALLOWED_VIDEO_EXTENSIONS', ('mp4', 'mov', 'avi', 'm4v')))
    PASSWORD_MIN_LENGTH = env_int('DXTONIA_PASSWORD_MIN_LENGTH', 8)
    ACTIVE_SESSION_IDLE_TIMEOUT_SECONDS = env_int('DXTONIA_ACTIVE_SESSION_IDLE_TIMEOUT_SECONDS', 30 * 60)
    ACTIVE_USER_ACTIVITY_WINDOW_SECONDS = env_int('DXTONIA_ACTIVE_USER_ACTIVITY_WINDOW_SECONDS', 24 * 60 * 60)
    RECENT_LOGIN_WINDOW_SECONDS = env_int('DXTONIA_RECENT_LOGIN_WINDOW_SECONDS', 24 * 60 * 60)
    SESSION_ACTIVITY_TOUCH_INTERVAL_SECONDS = env_int('DXTONIA_SESSION_ACTIVITY_TOUCH_INTERVAL_SECONDS', 60)
    PROJECT_LOG_VIEW_MAX_LINES = env_int('DXTONIA_PROJECT_LOG_VIEW_MAX_LINES', 250)
    ADMIN_PROJECT_LOG_VIEW_MAX_LINES = env_int('DXTONIA_ADMIN_PROJECT_LOG_VIEW_MAX_LINES', 200)
    HOME_PROJECTS_PAGE_SIZE_OPTIONS = env_int_csv('DXTONIA_HOME_PROJECTS_PAGE_SIZE_OPTIONS', (6, 9, 12, 24))
    HOME_PROJECTS_DEFAULT_PAGE_SIZE = env_int('DXTONIA_HOME_PROJECTS_DEFAULT_PAGE_SIZE', HOME_PROJECTS_PAGE_SIZE_OPTIONS[0])
    WORKFLOW_RUN_HISTORY_LIMIT = env_int('DXTONIA_WORKFLOW_RUN_HISTORY_LIMIT', 50)
    OPERATIONAL_ALERT_QUEUE_DEPTH_WARNING = env_int('DXTONIA_OPERATIONAL_ALERT_QUEUE_DEPTH_WARNING', 5)
    OPERATIONAL_ALERT_QUEUE_DEPTH_CRITICAL = env_int('DXTONIA_OPERATIONAL_ALERT_QUEUE_DEPTH_CRITICAL', 10)
    OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_WARNING_SECONDS = env_int('DXTONIA_OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_WARNING_SECONDS', 15 * 60)
    OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_CRITICAL_SECONDS = env_int('DXTONIA_OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_CRITICAL_SECONDS', 30 * 60)
    OPERATIONAL_ALERT_RECENT_FAILURE_WINDOW_SECONDS = env_int('DXTONIA_OPERATIONAL_ALERT_RECENT_FAILURE_WINDOW_SECONDS', 60 * 60)
    OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_WARNING = env_int('DXTONIA_OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_WARNING', 3)
    OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_CRITICAL = env_int('DXTONIA_OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_CRITICAL', 5)
    OPERATIONAL_ALERT_NOTIFICATION_COOLDOWN_SECONDS = env_int('DXTONIA_OPERATIONAL_ALERT_NOTIFICATION_COOLDOWN_SECONDS', 15 * 60)
    TRACKING_MIN_CONFIDENCE_THRESHOLD = env_float('DXTONIA_TRACKING_MIN_CONFIDENCE_THRESHOLD', 0.5)
    TRACKING_MIN_VALID_KEYPOINTS = env_int('DXTONIA_TRACKING_MIN_VALID_KEYPOINTS', 20)
    TRACKING_GAP_DETECTION_WINDOW = env_int('DXTONIA_TRACKING_GAP_DETECTION_WINDOW', 10)
    HOC_MODEL_DIR = os.environ.get('DXTONIA_HOC_MODEL_DIR') or os.path.join(MODELS_FOLDER, 'HOCmodel')
    SEVERITY_MODEL_PATH = os.environ.get('DXTONIA_SEVERITY_MODEL_PATH') or os.path.join(MODELS_FOLDER, 'severity', 'model.pt')
    SEVERITY_PREDICTOR = os.environ.get('DXTONIA_SEVERITY_PREDICTOR') or ''
    OPENPOSE_SEARCH_DIRS = env_csv('DXTONIA_OPENPOSE_SEARCH_DIRS', (
        os.path.join(BASE_DIR, 'openpose_src', 'openpose'),
        os.path.join(BASE_DIR, 'openpose'),
    ))
    EXIFTOOL_PATH = os.environ.get('DXTONIA_EXIFTOOL_PATH') or ''
    FFMPEG_PATH = os.environ.get('DXTONIA_FFMPEG_PATH') or ''
    ADMIN_EMAILS = tuple(email.strip().lower() for email in env_csv('DXTONIA_ADMIN_EMAILS', ()) if email.strip())
    ADMIN_EMAIL_AUTO_GRANT = env_bool('DXTONIA_ADMIN_EMAIL_AUTO_GRANT', False)
    HEALTHCHECK_REDIS_REQUIRED = os.environ.get('DXTONIA_HEALTHCHECK_REDIS_REQUIRED', '').strip().lower() in {'1', 'true', 'yes', 'on'}
    SENTRY_DSN = os.environ.get('DXTONIA_SENTRY_DSN') or ''
    SENTRY_ENVIRONMENT = os.environ.get('DXTONIA_SENTRY_ENVIRONMENT') or 'development'
    SENTRY_TRACES_SAMPLE_RATE = env_float('DXTONIA_SENTRY_TRACES_SAMPLE_RATE', 0.0)
