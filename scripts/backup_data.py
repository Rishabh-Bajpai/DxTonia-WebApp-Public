#!/usr/bin/env python

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import create_app
from config import Config


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')


def backup_directory_name(prefix: str, timestamp: str) -> str:
    normalized_prefix = (prefix or 'dxtonia-backup').strip().replace(' ', '-')
    return f'{normalized_prefix}-{timestamp}'


def copy_sqlite_database(source_path: Path, destination_path: Path) -> None:
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(source_path) as source_conn:
        with sqlite3.connect(destination_path) as destination_conn:
            source_conn.backup(destination_conn)


def copy_tree(source_path: Path, destination_path: Path, *, ignore=None) -> None:
    shutil.copytree(source_path, destination_path, dirs_exist_ok=True, ignore=ignore)


def copy_file(source_path: Path, destination_path: Path) -> None:
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_path, destination_path)


def collect_backup_items(app_config: dict) -> list[dict]:
    items = [
        {
            'name': 'database',
            'source': Path(app_config['DATABASE_PATH']),
            'relative_destination': Path('database') / Path(app_config['DATABASE_PATH']).name,
            'kind': 'sqlite',
            'required': True,
        },
        {
            'name': 'instance',
            'source': Path(app_config['INSTANCE_FOLDER']),
            'relative_destination': Path('instance'),
            'kind': 'directory',
            'required': False,
        },
        {
            'name': 'uploads',
            'source': Path(app_config['UPLOAD_FOLDER']),
            'relative_destination': Path('uploads'),
            'kind': 'directory',
            'required': False,
        },
        {
            'name': 'outputs',
            'source': Path(app_config['OUTPUT_FOLDER']),
            'relative_destination': Path('outputs'),
            'kind': 'directory',
            'required': False,
        },
    ]
    return items


def create_backup_manifest(*, backup_dir: Path, created_at: str, app_config: dict, copied_items: list[dict], pruned_backups: list[str]) -> dict:
    return {
        'created_at': created_at,
        'backup_dir': str(backup_dir),
        'backup_name': backup_dir.name,
        'backup_root': str(Path(app_config['BACKUP_ROOT'])),
        'name_prefix': app_config['BACKUP_NAME_PREFIX'],
        'retention_count': int(app_config['BACKUP_RETENTION_COUNT']),
        'database_path': app_config['DATABASE_PATH'],
        'instance_folder': app_config['INSTANCE_FOLDER'],
        'upload_folder': app_config['UPLOAD_FOLDER'],
        'output_folder': app_config['OUTPUT_FOLDER'],
        'copied_items': copied_items,
        'pruned_backups': pruned_backups,
    }


def load_backup_manifest(backup_dir: Path) -> dict | None:
    manifest_path = backup_dir / 'manifest.json'
    if not manifest_path.is_file():
        return None
    return json.loads(manifest_path.read_text(encoding='utf-8'))


def compute_directory_size(path: Path) -> int:
    total_size = 0
    for child in path.rglob('*'):
        if not child.is_file():
            continue
        try:
            total_size += child.stat().st_size
        except OSError:
            continue
    return total_size


def list_backups(backup_root: Path, *, prefix: str | None = None) -> list[dict]:
    resolved_root = Path(backup_root)
    if not resolved_root.exists():
        return []

    backups = []
    for child in resolved_root.iterdir():
        if not child.is_dir():
            continue
        if prefix and not child.name.startswith(f'{prefix}-'):
            continue
        manifest = load_backup_manifest(child)
        if manifest is None:
            continue
        copied_items = manifest.get('copied_items') or []
        backups.append({
            'backup_name': manifest.get('backup_name') or child.name,
            'backup_dir': str(child),
            'manifest_path': str(child / 'manifest.json'),
            'created_at': manifest.get('created_at'),
            'manifest': manifest,
            'copied_item_count': len(copied_items),
            'copied_items': copied_items,
            'copied_item_names': [item.get('name') for item in copied_items if item.get('name')],
            'total_size_bytes': compute_directory_size(child),
        })

    backups.sort(key=lambda item: item.get('backup_name') or '', reverse=True)
    return backups


def prune_old_backups(backup_root: Path, *, prefix: str, keep_last: int, skip_name: str | None = None) -> list[str]:
    matching_dirs = [
        path for path in backup_root.iterdir()
        if path.is_dir() and path.name.startswith(f'{prefix}-') and path.name != (skip_name or '')
    ]
    if skip_name:
        current_backup = backup_root / skip_name
        if current_backup.is_dir() and current_backup.name.startswith(f'{prefix}-'):
            matching_dirs.append(current_backup)
    matching_dirs.sort(key=lambda path: path.name, reverse=True)
    pruned = []
    for path in matching_dirs[max(0, keep_last):]:
        if skip_name and path.name == skip_name:
            continue
        shutil.rmtree(path)
        pruned.append(path.name)
    return pruned


def run_backup(app_config: dict, *, backup_root: Path | None = None, keep_last: int | None = None, name_prefix: str | None = None) -> dict:
    resolved_backup_root = Path(backup_root or app_config['BACKUP_ROOT'])
    resolved_keep_last = max(1, int(keep_last if keep_last is not None else app_config['BACKUP_RETENTION_COUNT']))
    resolved_prefix = (name_prefix or app_config['BACKUP_NAME_PREFIX']).strip() or 'dxtonia-backup'
    created_at = utc_timestamp()
    backup_dir = resolved_backup_root / backup_directory_name(resolved_prefix, created_at)

    resolved_backup_root.mkdir(parents=True, exist_ok=True)
    backup_dir.mkdir(parents=True, exist_ok=False)

    copied_items = []
    manifest_path = backup_dir / 'manifest.json'
    manifest_written = False
    try:
        for item in collect_backup_items(app_config):
            source_path = item['source']
            if not source_path.exists():
                if item.get('required'):
                    raise FileNotFoundError(f'Missing required backup source: {source_path}')
                continue

            destination_path = backup_dir / item['relative_destination']
            if item['kind'] == 'sqlite':
                copy_sqlite_database(source_path, destination_path)
            elif item['kind'] == 'directory':
                ignore = None
                if item['name'] == 'instance':
                    db_name = Path(app_config['DATABASE_PATH']).name
                    excluded = {db_name, f'{db_name}-wal', f'{db_name}-shm', f'{db_name}-journal'}
                    ignore = lambda _dir, names, _excluded=excluded: [n for n in names if n in _excluded]
                copy_tree(source_path, destination_path, ignore=ignore)
            else:
                copy_file(source_path, destination_path)

            copied_items.append({
                'name': item['name'],
                'source': str(source_path),
                'destination': str(destination_path),
                'kind': item['kind'],
            })

        # Complete the new backup and its manifest before pruning anything:
        # if the manifest write fails, older valid backups must remain
        # untouched to honor the retention policy.
        manifest = create_backup_manifest(
            backup_dir=backup_dir,
            created_at=created_at,
            app_config={
                **app_config,
                'BACKUP_ROOT': str(resolved_backup_root),
                'BACKUP_RETENTION_COUNT': resolved_keep_last,
                'BACKUP_NAME_PREFIX': resolved_prefix,
            },
            copied_items=copied_items,
            pruned_backups=[],
        )
        manifest_path.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        manifest_written = True

        pruned_backups = prune_old_backups(
            resolved_backup_root,
            prefix=resolved_prefix,
            keep_last=resolved_keep_last,
            skip_name=backup_dir.name,
        )
        manifest['pruned_backups'] = pruned_backups
        manifest_path.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        return {
            'backup_dir': str(backup_dir),
            'manifest_path': str(manifest_path),
            'created_at': created_at,
            'copied_items': copied_items,
            'pruned_backups': pruned_backups,
        }
    except Exception:
        # Only remove the new directory when it never became a complete,
        # manifest-backed backup. A finished backup is always kept, even if
        # retention pruning afterwards fails.
        if not manifest_written:
            shutil.rmtree(backup_dir, ignore_errors=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description='Create a full DxTonia local backup with retention pruning.')
    parser.add_argument('--backup-root', help='Override the configured backup root for this run.')
    parser.add_argument('--keep-last', type=int, help='Override how many backups to retain.')
    parser.add_argument('--name-prefix', help='Override the backup directory name prefix.')
    args = parser.parse_args()

    app = create_app(Config)
    with app.app_context():
        report = run_backup(
            app.config,
            backup_root=Path(args.backup_root) if args.backup_root else None,
            keep_last=args.keep_last,
            name_prefix=args.name_prefix,
        )

    print(f"Created backup: {report['backup_dir']}")
    print(f"Manifest: {report['manifest_path']}")
    print(f"Copied items: {len(report['copied_items'])}")
    for item in report['copied_items']:
        print(f"- {item['name']}: {item['destination']}")
    if report['pruned_backups']:
        print('Pruned backups:')
        for backup_name in report['pruned_backups']:
            print(f'- {backup_name}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
