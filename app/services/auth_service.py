import hashlib
import os
import re
import secrets
import shutil
import sqlite3
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

from app.extensions import db
from app.models import User, UserSession


EMAIL_PATTERN = re.compile(r'^[^\s@]+@[^\s@]+\.[^\s@]+$')


class AuthService:
    @staticmethod
    def _timestamp_now():
        return datetime.now().isoformat()

    @staticmethod
    def _parse_iso_timestamp(value):
        if not value:
            return None
        try:
            return datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _active_session_idle_timeout_seconds():
        return int(current_app.config.get('ACTIVE_SESSION_IDLE_TIMEOUT_SECONDS', 30 * 60) or 0)

    @staticmethod
    def _active_user_activity_window_seconds():
        return int(current_app.config.get('ACTIVE_USER_ACTIVITY_WINDOW_SECONDS', 24 * 60 * 60) or 0)

    @staticmethod
    def _recent_login_window_seconds():
        return int(current_app.config.get('RECENT_LOGIN_WINDOW_SECONDS', 24 * 60 * 60) or 0)

    @staticmethod
    def _session_touch_interval_seconds():
        return int(current_app.config.get('SESSION_ACTIVITY_TOUCH_INTERVAL_SECONDS', 60) or 0)

    @staticmethod
    def get_admin_emails():
        configured = current_app.config.get('ADMIN_EMAILS', ()) or ()
        return {str(email).strip().lower() for email in configured if str(email).strip()}

    @staticmethod
    def is_admin_email(email):
        return (email or '').strip().lower() in AuthService.get_admin_emails()

    @staticmethod
    def _admin_auto_grant_enabled():
        """Whether a bare ADMIN_EMAILS match may grant admin rights.

        When disabled (production), public self-registration can never mint an
        administrator: matching emails stay non-admin until an operator
        explicitly provisions the account (see scripts/grant_admin.py).
        """
        try:
            return bool(current_app.config.get('ADMIN_EMAIL_AUTO_GRANT', False))
        except RuntimeError:
            return False

    @staticmethod
    def _sync_user_admin_flag(user):
        if user is None:
            return None

        email = (user.email or '').strip().lower()
        in_admin_list = email in AuthService.get_admin_emails()
        if in_admin_list and not AuthService._admin_auto_grant_enabled():
            # Pre-provisioned admins keep their flag, but an email match
            # alone never promotes (or demotes) anyone here.
            return user

        should_be_admin = in_admin_list
        if bool(user.is_admin) != should_be_admin:
            user.is_admin = should_be_admin
            user.updated_at = AuthService._timestamp_now()
            db.session.commit()

        return user

    @staticmethod
    def _hash_session_token(raw_token):
        return hashlib.sha256(str(raw_token).encode('utf-8')).hexdigest()

    @staticmethod
    def create_session(user_id):
        if user_id is None:
            raise ValueError('User not found')

        timestamp = AuthService._timestamp_now()
        raw_token = secrets.token_urlsafe(32)
        session_record = UserSession(
            user_id=user_id,
            session_token=AuthService._hash_session_token(raw_token),
            created_at=timestamp,
            last_seen_at=timestamp,
            revoked_at=None,
        )
        db.session.add(session_record)
        db.session.commit()
        return raw_token

    @staticmethod
    def revoke_session(session_token):
        if not session_token:
            return False

        hashed_token = AuthService._hash_session_token(session_token)
        session_record = db.session.execute(
            db.select(UserSession).where(UserSession.session_token.in_((hashed_token, session_token)))
        ).scalar_one_or_none()
        if session_record is None or session_record.revoked_at:
            return False

        session_record.revoked_at = AuthService._timestamp_now()
        db.session.commit()
        return True

    @staticmethod
    def validate_session(user_id, session_token, touch=False):
        if user_id is None or not session_token:
            return False

        hashed_token = AuthService._hash_session_token(session_token)
        session_record = db.session.execute(
            db.select(UserSession).where(
                UserSession.user_id == user_id,
                UserSession.session_token.in_((hashed_token, session_token)),
                UserSession.revoked_at.is_(None),
            )
        ).scalar_one_or_none()
        if session_record is None:
            return False

        now = datetime.now()
        last_seen = AuthService._parse_iso_timestamp(session_record.last_seen_at)
        idle_timeout_seconds = AuthService._active_session_idle_timeout_seconds()
        if last_seen and idle_timeout_seconds > 0 and last_seen < (now - timedelta(seconds=idle_timeout_seconds)):
            session_record.revoked_at = now.isoformat()
            db.session.commit()
            return False

        if touch:
            touch_interval_seconds = AuthService._session_touch_interval_seconds()
            should_touch = last_seen is None
            if not should_touch:
                elapsed_since_seen = (now - last_seen).total_seconds() if last_seen is not None else 0
                should_touch = elapsed_since_seen >= max(0, touch_interval_seconds)
            if should_touch:
                session_record.last_seen_at = now.isoformat()
                db.session.commit()

        return True

    @staticmethod
    def get_session_activity_metrics():
        now = datetime.now()
        idle_timeout_seconds = AuthService._active_session_idle_timeout_seconds()
        active_user_window_seconds = AuthService._active_user_activity_window_seconds()
        recent_login_window_seconds = AuthService._recent_login_window_seconds()
        active_cutoff = now - timedelta(seconds=idle_timeout_seconds) if idle_timeout_seconds > 0 else None
        recent_activity_cutoff = now - timedelta(seconds=active_user_window_seconds) if active_user_window_seconds > 0 else None
        recent_login_cutoff = now - timedelta(seconds=recent_login_window_seconds) if recent_login_window_seconds > 0 else None

        rows = db.session.execute(
            db.select(UserSession, User).join(User, User.id == UserSession.user_id).where(UserSession.revoked_at.is_(None))
        ).all()

        metrics = {
            'active_session_count': 0,
            'active_user_count': 0,
            'recent_login_count': 0,
            'users_with_recent_activity_count': 0,
            'active_session_idle_timeout_seconds': idle_timeout_seconds,
            'active_user_activity_window_seconds': active_user_window_seconds,
            'recent_login_window_seconds': recent_login_window_seconds,
            'recent_user_activity': [],
            'user_activity_by_user_id': {},
        }
        active_user_ids = set()
        recent_activity_user_ids = set()

        for session_record, user in rows:
            created_at = AuthService._parse_iso_timestamp(session_record.created_at)
            last_seen_at = AuthService._parse_iso_timestamp(session_record.last_seen_at)
            is_active_session = bool(last_seen_at) and (active_cutoff is None or last_seen_at >= active_cutoff)
            is_recent_activity = bool(last_seen_at) and (recent_activity_cutoff is None or last_seen_at >= recent_activity_cutoff)
            is_recent_login = bool(created_at) and (recent_login_cutoff is None or created_at >= recent_login_cutoff)

            user_bucket = metrics['user_activity_by_user_id'].setdefault(user.id, {
                'user_id': user.id,
                'email': user.email,
                'full_name': user.full_name,
                'is_admin': bool(user.is_admin),
                'active_session_count': 0,
                'recent_login_count': 0,
                'latest_login_at': None,
                'latest_seen_at': None,
                'has_recent_activity': False,
            })

            if is_active_session:
                metrics['active_session_count'] += 1
                active_user_ids.add(user.id)
                user_bucket['active_session_count'] += 1

            if is_recent_login:
                metrics['recent_login_count'] += 1
                user_bucket['recent_login_count'] += 1

            if is_recent_activity:
                recent_activity_user_ids.add(user.id)
                user_bucket['has_recent_activity'] = True

            if session_record.created_at and session_record.created_at >= (user_bucket['latest_login_at'] or ''):
                user_bucket['latest_login_at'] = session_record.created_at
            if session_record.last_seen_at and session_record.last_seen_at >= (user_bucket['latest_seen_at'] or ''):
                user_bucket['latest_seen_at'] = session_record.last_seen_at

        metrics['active_user_count'] = len(active_user_ids)
        metrics['users_with_recent_activity_count'] = len(recent_activity_user_ids)
        metrics['recent_user_activity'] = sorted(
            metrics['user_activity_by_user_id'].values(),
            key=lambda item: item.get('latest_seen_at') or item.get('latest_login_at') or '',
            reverse=True,
        )[:6]
        return metrics

    @staticmethod
    def get_db_path():
        return current_app.config['DATABASE_PATH']

    @staticmethod
    def _legacy_connection():
        connection = sqlite3.connect(AuthService.get_db_path())
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _get_legacy_user_columns(connection):
        rows = connection.execute('PRAGMA table_info(users)').fetchall()
        return {row['name'] for row in rows}

    @staticmethod
    def _purge_output_directory(identifier):
        if not identifier:
            return

        output_dir = os.path.join(current_app.config['OUTPUT_FOLDER'], identifier)
        if os.path.exists(output_dir):
            shutil.rmtree(output_dir)

    @staticmethod
    def _purge_legacy_users(connection):
        columns = AuthService._get_legacy_user_columns(connection)
        if 'email' not in columns:
            return

        select_columns = ['id', 'email', 'storage_key']
        if 'username' in columns:
            select_columns.append('username')

        rows = connection.execute(f"SELECT {', '.join(select_columns)} FROM users").fetchall()

        legacy_user_ids = []
        for row in rows:
            email = (row['email'] or '').strip().lower()
            if EMAIL_PATTERN.match(email):
                continue

            legacy_user_ids.append(row['id'])
            AuthService._purge_output_directory(row['storage_key'])
            if 'username' in row.keys():
                AuthService._purge_output_directory(row['username'])
            AuthService._purge_output_directory(row['email'])

        if legacy_user_ids:
            placeholders = ','.join('?' for _ in legacy_user_ids)
            connection.execute(f'DELETE FROM users WHERE id IN ({placeholders})', legacy_user_ids)

    @staticmethod
    def _rebuild_legacy_users_table(connection):
        columns = AuthService._get_legacy_user_columns(connection)
        if 'username' not in columns:
            return

        connection.execute(
            '''
            CREATE TABLE users_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE,
                full_name TEXT,
                storage_key TEXT UNIQUE,
                password_hash TEXT NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            '''
        )

        rows = connection.execute(
            'SELECT id, email, storage_key, password_hash, created_at, updated_at FROM users'
        ).fetchall()

        for row in rows:
            email = (row['email'] or '').strip().lower()
            if not EMAIL_PATTERN.match(email):
                continue

            storage_key = row['storage_key'] or f'user_{row["id"]}'
            connection.execute(
                '''
                INSERT INTO users_v2 (id, email, full_name, storage_key, password_hash, is_admin, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ''',
                (
                    row['id'],
                    email,
                    None,
                    storage_key,
                    row['password_hash'],
                    1 if AuthService.is_admin_email(email) else 0,
                    row['created_at'],
                    row['updated_at'],
                )
            )

        connection.execute('DROP TABLE users')
        connection.execute('ALTER TABLE users_v2 RENAME TO users')

    @staticmethod
    def _ensure_storage_keys():
        users_without_keys = db.session.execute(
            db.select(User).where((User.storage_key.is_(None)) | (User.storage_key == ''))
        ).scalars().all()

        for user in users_without_keys:
            user.storage_key = f'user_{user.id}'

        if users_without_keys:
            db.session.commit()

    @staticmethod
    def _ensure_admin_flags():
        admin_emails = AuthService.get_admin_emails()
        auto_grant = AuthService._admin_auto_grant_enabled()
        users = db.session.execute(db.select(User)).scalars().all()
        updates_made = False

        for user in users:
            should_be_admin = user.email in admin_emails
            if should_be_admin and not auto_grant:
                # Without auto-grant, an email match alone never promotes a
                # new account; only an operator-provisioned flag is honored.
                continue
            if bool(user.is_admin) != should_be_admin:
                user.is_admin = should_be_admin
                updates_made = True

        if updates_made:
            db.session.commit()

    @staticmethod
    def init_db():
        db_path = AuthService.get_db_path()
        os.makedirs(os.path.dirname(db_path), exist_ok=True)

        with AuthService._legacy_connection() as connection:
            table_exists = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='users'"
            ).fetchone()

            if table_exists:
                AuthService._rebuild_legacy_users_table(connection)
                columns = AuthService._get_legacy_user_columns(connection)
                if 'email' not in columns:
                    connection.execute('ALTER TABLE users ADD COLUMN email TEXT')
                if 'full_name' not in columns:
                    connection.execute('ALTER TABLE users ADD COLUMN full_name TEXT')
                if 'storage_key' not in columns:
                    connection.execute('ALTER TABLE users ADD COLUMN storage_key TEXT')
                if 'is_admin' not in columns:
                    connection.execute('ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0')
                AuthService._purge_legacy_users(connection)
                connection.commit()

        db.create_all()
        db.session.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email)'))
        db.session.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS idx_users_storage_key ON users(storage_key)'))
        db.session.commit()

        AuthService._ensure_storage_keys()
        AuthService._ensure_admin_flags()

    @staticmethod
    def validate_email(email):
        normalized = (email or '').strip().lower()
        if not normalized:
            raise ValueError('Email is required')
        if len(normalized) > 254:
            raise ValueError('Email must be 254 characters or fewer')
        if not EMAIL_PATTERN.match(normalized):
            raise ValueError('Enter a valid email address')
        return normalized

    @staticmethod
    def validate_password(password):
        candidate = password or ''
        min_length = current_app.config.get('PASSWORD_MIN_LENGTH', 8)
        if len(candidate) < min_length:
            raise ValueError(f'Password must be at least {min_length} characters long')
        if not re.search(r'[A-Za-z]', candidate) or not re.search(r'\d', candidate):
            raise ValueError('Password must include at least one letter and one number')
        return candidate

    @staticmethod
    def validate_full_name(full_name):
        normalized = (full_name or '').strip()
        if not normalized:
            return None
        if len(normalized) > 255:
            raise ValueError('Name must be 255 characters or fewer')
        return normalized

    @staticmethod
    def create_user(email, password):
        normalized_email = AuthService.validate_email(email)
        validated_password = AuthService.validate_password(password)
        timestamp = AuthService._timestamp_now()

        existing_user = db.session.execute(
            db.select(User).where(func.lower(User.email) == normalized_email)
        ).scalar_one_or_none()
        if existing_user:
            raise ValueError('An account with that email already exists')

        user = User(
            email=normalized_email,
            storage_key=f'pending_{secrets.token_hex(16)}',
            password_hash=generate_password_hash(validated_password),
            is_admin=AuthService.is_admin_email(normalized_email) and AuthService._admin_auto_grant_enabled(),
            created_at=timestamp,
            updated_at=timestamp,
        )
        db.session.add(user)
        try:
            db.session.flush()
            user.storage_key = f'user_{user.id}'
            db.session.commit()
        except IntegrityError as exc:
            db.session.rollback()
            raise ValueError('An account with that email already exists') from exc

        return user.to_dict()

    @staticmethod
    def authenticate(email, password):
        normalized_email = AuthService.validate_email(email)
        user = db.session.execute(
            db.select(User).where(func.lower(User.email) == normalized_email)
        ).scalar_one_or_none()

        if user is None or not check_password_hash(user.password_hash, password or ''):
            raise ValueError('Invalid email or password')

        user = AuthService._sync_user_admin_flag(user)

        if not user.storage_key:
            user.storage_key = f'user_{user.id}'
            db.session.commit()

        return user.to_dict()

    @staticmethod
    def get_user_by_id(user_id):
        if user_id is None:
            return None

        user = db.session.get(User, user_id)
        if user is None:
            return None

        user = AuthService._sync_user_admin_flag(user)

        if not user.storage_key:
            user.storage_key = f'user_{user.id}'
            db.session.commit()

        return user.to_dict()

    @staticmethod
    def get_user_by_email(email):
        normalized_email = AuthService.validate_email(email)
        user = db.session.execute(
            db.select(User).where(func.lower(User.email) == normalized_email)
        ).scalar_one_or_none()
        if user is None:
            return None

        user = AuthService._sync_user_admin_flag(user)

        return user.to_dict()

    @staticmethod
    def list_users():
        users = db.session.execute(db.select(User).order_by(User.email.asc())).scalars().all()
        return [user.to_dict() for user in users]

    @staticmethod
    def update_profile(user_id, full_name):
        if user_id is None:
            raise ValueError('User not found')

        user = db.session.get(User, user_id)
        if user is None:
            raise ValueError('User not found')

        user.full_name = AuthService.validate_full_name(full_name)
        user.updated_at = AuthService._timestamp_now()
        db.session.commit()
        return user.to_dict()

    @staticmethod
    def change_password(user_id, current_password, new_password):
        if user_id is None:
            raise ValueError('User not found')

        user = db.session.get(User, user_id)
        if user is None:
            raise ValueError('User not found')

        if not check_password_hash(user.password_hash, current_password or ''):
            raise ValueError('Current password is incorrect')

        validated_password = AuthService.validate_password(new_password)
        if check_password_hash(user.password_hash, validated_password):
            raise ValueError('New password must be different from the current password')

        now_ts = AuthService._timestamp_now()
        user.password_hash = generate_password_hash(validated_password)
        user.updated_at = now_ts
        db.session.execute(
            db.update(UserSession)
            .where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
            .values(revoked_at=now_ts)
        )
        db.session.commit()

        return user.to_dict()

    @staticmethod
    def delete_user_data(user_id):
        if user_id is None:
            raise ValueError('User not found')

        user = db.session.get(User, user_id)
        if user is None:
            raise ValueError('User not found')

        AuthService._purge_output_directory(user.storage_key)
        user.updated_at = AuthService._timestamp_now()
        db.session.commit()
        return user.to_dict()

    @staticmethod
    def delete_user(user_id):
        if user_id is None:
            raise ValueError('User not found')

        user = db.session.get(User, user_id)
        if user is None:
            raise ValueError('User not found')

        AuthService._purge_output_directory(user.storage_key)
        db.session.execute(db.delete(UserSession).where(UserSession.user_id == user_id))
        db.session.delete(user)
        db.session.commit()
        return True
