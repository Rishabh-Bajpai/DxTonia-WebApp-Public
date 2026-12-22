#!/usr/bin/env python

"""Provision or revoke DxTonia administrator access for an existing account.

Administrator access must never come from public self-registration alone: an
account whose email merely matches ``DXTONIA_ADMIN_EMAILS`` stays a regular
user while ``DXTONIA_ADMIN_EMAIL_AUTO_GRANT`` is disabled (the production
default). An operator with shell access to the app host runs this script to
elevate a pre-existing account instead::

    python scripts/grant_admin.py admin@example.com

Granting refuses emails that are not listed in ``DXTONIA_ADMIN_EMAILS``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy import func  # noqa: E402

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import User  # noqa: E402
from app.services.auth_service import AuthService  # noqa: E402
from config import Config  # noqa: E402


def provision_admin(email: str, *, revoke: bool = False) -> dict:
    """Grant (or revoke) admin rights for an existing user account."""
    normalized_email = AuthService.validate_email(email)
    user = db.session.execute(
        db.select(User).where(func.lower(User.email) == normalized_email)
    ).scalar_one_or_none()
    if user is None:
        raise LookupError(
            f'No account found for {normalized_email}. Create the account first, then provision it.'
        )

    if not revoke and not AuthService.is_admin_email(normalized_email):
        raise ValueError(
            f'Refusing to grant admin: {normalized_email} is not listed in DXTONIA_ADMIN_EMAILS.'
        )

    user.is_admin = not revoke
    user.updated_at = AuthService._timestamp_now()
    db.session.commit()
    return {'email': user.email, 'is_admin': bool(user.is_admin)}


def main() -> int:
    parser = argparse.ArgumentParser(
        description='Grant or revoke DxTonia administrator access for an existing user account.'
    )
    parser.add_argument('email', help='Email address of the existing account to provision.')
    parser.add_argument('--revoke', action='store_true', help='Revoke admin access instead of granting it.')
    args = parser.parse_args()

    app = create_app(Config)
    with app.app_context():
        try:
            result = provision_admin(args.email, revoke=args.revoke)
        except (ValueError, LookupError) as exc:
            print(f'Error: {exc}')
            return 1

    action = 'Revoked admin access for' if args.revoke else 'Granted admin access to'
    print(f"{action} {result['email']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
