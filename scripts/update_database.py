#!/usr/bin/env python

from __future__ import annotations

import logging
import sys
from pathlib import Path

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.extensions import Base
from app.models import User
from config import Config

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)


def build_column_sql(column, engine) -> str:
    pieces = [f'"{column.name}"', column.type.compile(dialect=engine.dialect)]
    default = column.server_default
    has_default = default is not None and getattr(default, "arg", None) is not None
    if not column.nullable and not column.primary_key and has_default:
        pieces.append("NOT NULL")
    if has_default:
        pieces.append(f"DEFAULT {default.arg}")
    return " ".join(str(piece) for piece in pieces)


def ensure_users_indexes(session) -> None:
    session.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email)"))
    session.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_storage_key ON users(storage_key)"))
    session.commit()


def update_database() -> None:
    logger.info("Starting DxTonia database update...")
    logger.info("Database: %s", Config.SQLALCHEMY_DATABASE_URI)

    if Config.SQLALCHEMY_DATABASE_URI.startswith("sqlite:///"):
        Path(Config.DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(Config.SQLALCHEMY_DATABASE_URI, future=True)
    session = sessionmaker(bind=engine)()

    try:
        logger.info("Ensuring database tables exist...")
        Base.metadata.create_all(engine)

        inspector = inspect(engine)
        table_name = User.__tablename__

        logger.info("Inspecting table: %s", table_name)
        existing_columns = {column["name"] for column in inspector.get_columns(table_name)}
        added_columns = []

        for column in User.__table__.columns:
            if column.name in existing_columns or column.primary_key:
                continue

            logger.info("  [+] Adding missing column: %s", column.name)
            sql = text(f'ALTER TABLE "{table_name}" ADD COLUMN {build_column_sql(column, engine)}')
            session.execute(sql)
            session.commit()
            added_columns.append(column.name)

        ensure_users_indexes(session)

        if added_columns:
            logger.info("Added columns: %s", ", ".join(added_columns))
        else:
            logger.info("No missing columns found.")

        logger.info("DxTonia database update complete.")
    except Exception as exc:
        session.rollback()
        logger.error("Update failed: %s", exc)
        raise
    finally:
        session.close()


if __name__ == "__main__":
    update_database()
