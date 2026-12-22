#!/usr/bin/env python

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from sqlalchemy import create_engine

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.extensions import Base
from app import models  # noqa: F401
from config import Config


def clear_directory_contents(directory: str) -> int:
    removed_entries = 0
    os.makedirs(directory, exist_ok=True)

    for entry in os.listdir(directory):
        path = os.path.join(directory, entry)
        if os.path.isdir(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
        removed_entries += 1

    return removed_entries


def clear_database() -> None:
    database_uri = Config.SQLALCHEMY_DATABASE_URI

    print("WARNING: This will delete all DxTonia data.")
    print(f"Database: {database_uri}")
    print(f"Outputs: {Config.OUTPUT_FOLDER}")
    print(f"Uploads: {Config.UPLOAD_FOLDER}")

    confirm1 = input("Are you sure you want to continue? (yes/no): ").strip().lower()
    if confirm1 != "yes":
        print("Aborting.")
        return

    print("This is your final warning. This action cannot be undone.")
    confirm2 = input("Type 'delete all dxtonia data' to confirm: ").strip()
    if confirm2 != "delete all dxtonia data":
        print("Aborting.")
        return

    if database_uri.startswith("sqlite:///"):
        Path(Config.DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(database_uri, future=True)

    print("Dropping database tables...")
    Base.metadata.drop_all(engine)

    print("Recreating database schema...")
    Base.metadata.create_all(engine)

    removed_outputs = clear_directory_contents(Config.OUTPUT_FOLDER)
    removed_uploads = clear_directory_contents(Config.UPLOAD_FOLDER)

    print(f"Removed {removed_outputs} entries from outputs.")
    print(f"Removed {removed_uploads} entries from uploads.")
    print("DxTonia database and project data cleared successfully.")


if __name__ == "__main__":
    clear_database()
