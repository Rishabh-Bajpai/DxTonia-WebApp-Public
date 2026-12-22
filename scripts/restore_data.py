#!/usr/bin/env python

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import create_app
from config import Config


def load_manifest(backup_dir: Path) -> dict:
    manifest_path = backup_dir / 'manifest.json'
    if not manifest_path.is_file():
        raise FileNotFoundError(f'Manifest not found: {manifest_path}')
    return json.loads(manifest_path.read_text(encoding='utf-8'))


def resolve_backup_dir(path: Path) -> Path:
    resolved_path = path.resolve()
    if (resolved_path / 'manifest.json').is_file():
        return resolved_path

    if not resolved_path.is_dir():
        raise FileNotFoundError(f'Backup directory not found: {resolved_path}')

    candidates = [
        child for child in resolved_path.iterdir()
        if child.is_dir() and (child / 'manifest.json').is_file()
    ]
    if not candidates:
        raise FileNotFoundError(
            f'No backup manifest found in {resolved_path} and no timestamped child backups were detected.'
        )

    candidates.sort(key=lambda child: child.name, reverse=True)
    return candidates[0]


def build_restore_plan(manifest: dict, app_config: dict, *, backup_dir: Path | None = None) -> list[dict]:
    # Never trust the absolute backup_dir recorded when the backup was
    # created: backups can be moved, mounted elsewhere, or restored on another
    # host. Prefer the directory resolved for this run.
    resolved_dir = Path(backup_dir) if backup_dir is not None else Path(manifest['backup_dir'])
    db_name = Path(app_config['DATABASE_PATH']).name
    plan = [
        {
            'name': 'instance',
            'source': resolved_dir / 'instance',
            'destination': Path(app_config['INSTANCE_FOLDER']),
            'kind': 'directory',
            'required': False,
        },
        {
            'name': 'uploads',
            'source': resolved_dir / 'uploads',
            'destination': Path(app_config['UPLOAD_FOLDER']),
            'kind': 'directory',
            'required': False,
        },
        {
            'name': 'outputs',
            'source': resolved_dir / 'outputs',
            'destination': Path(app_config['OUTPUT_FOLDER']),
            'kind': 'directory',
            'required': False,
        },
        {
            'name': 'database',
            'source': resolved_dir / 'database' / db_name,
            'destination': Path(app_config['DATABASE_PATH']),
            'kind': 'file',
            'required': True,
        },
    ]
    return plan


def replace_directory(source: Path, destination: Path) -> None:
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination)


def replace_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = Path(f'{destination}{suffix}')
        if sidecar.exists():
            sidecar.unlink()
    shutil.copy2(source, destination)


def run_restore(app_config: dict, *, backup_dir: Path, force: bool = False, dry_run: bool = False) -> dict:
    resolved_backup_dir = resolve_backup_dir(Path(backup_dir))
    manifest = load_manifest(resolved_backup_dir)
    plan = build_restore_plan(manifest, app_config, backup_dir=resolved_backup_dir)
    actions = []

    for item in plan:
        source = item['source']
        destination = item['destination']
        if not source.exists():
            if item['required']:
                raise FileNotFoundError(f'Missing required restore source: {source}')
            continue
        actions.append({
            'name': item['name'],
            'source': str(source),
            'destination': str(destination),
            'kind': item['kind'],
            'destination_exists': destination.exists(),
        })

    if dry_run:
        return {
            'backup_dir': str(resolved_backup_dir),
            'manifest_created_at': manifest.get('created_at'),
            'restored_items': [],
            'planned_items': actions,
            'dry_run': True,
        }

    if not force:
        raise ValueError('Restore would overwrite live data. Re-run with force=True or --force after stopping the stack.')

    restored_items = []
    for item in plan:
        source = item['source']
        destination = item['destination']
        if not source.exists():
            if item['required']:
                raise FileNotFoundError(f'Missing required restore source: {source}')
            continue

        if item['kind'] == 'directory':
            replace_directory(source, destination)
        else:
            replace_file(source, destination)
        restored_items.append({
            'name': item['name'],
            'source': str(source),
            'destination': str(destination),
            'kind': item['kind'],
        })

    return {
        'backup_dir': str(resolved_backup_dir),
        'manifest_created_at': manifest.get('created_at'),
        'restored_items': restored_items,
        'planned_items': actions,
        'dry_run': False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description='Restore DxTonia local data from a backup directory.')
    parser.add_argument('backup_dir', help='Path to a timestamped backup directory containing manifest.json.')
    parser.add_argument('--dry-run', action='store_true', help='Show what would be restored without changing live data.')
    parser.add_argument('--force', action='store_true', help='Required for an actual restore because live data will be overwritten.')
    args = parser.parse_args()

    app = create_app(Config)
    with app.app_context():
        from app.extensions import db
        db.session.remove()
        db.engine.dispose()
        report = run_restore(
            app.config,
            backup_dir=Path(args.backup_dir),
            force=args.force,
            dry_run=args.dry_run,
        )

    if report['dry_run']:
        print(f"Dry-run restore plan from: {report['backup_dir']}")
        for item in report['planned_items']:
            print(f"- {item['name']}: {item['source']} -> {item['destination']}")
        return 0

    print(f"Restored backup: {report['backup_dir']}")
    for item in report['restored_items']:
        print(f"- {item['name']}: {item['destination']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
