#!/usr/bin/env python

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import create_app
from app.services.project_service import ProjectService
from config import Config


def print_entries(title: str, entries: list[dict]) -> None:
    print(f'\n{title}: {len(entries)}')
    for entry in entries:
        details = [entry.get('reason') or entry.get('skip_reason') or '']
        if entry.get('size_label'):
            details.append(entry['size_label'])
        if entry.get('age_hours') is not None:
            details.append(f"{entry['age_hours']}h old")
        print(f"- {entry['relative_path']} ({', '.join(part for part in details if part)})")


def main() -> int:
    parser = argparse.ArgumentParser(
        description='Remove stale DxTonia temp files and partial output artifacts under outputs/.'
    )
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Report stale artifacts without deleting anything.',
    )
    args = parser.parse_args()

    app = create_app(Config)
    with app.app_context():
        report = ProjectService.cleanup_stale_storage_artifacts(dry_run=args.dry_run)

    print(f"Output root: {report['root_path']}")
    print(f"Cleanup threshold: {report['min_age_hours']} hour(s)")
    print(f"Mode: {'dry-run' if args.dry_run else 'delete'}")

    if args.dry_run:
        print_entries('Would remove', report['stale_candidates'])
    else:
        print_entries('Removed', report['removed'])

    print_entries('Skipped', report['skipped'])

    if report['errors']:
        print(f"\nErrors: {len(report['errors'])}")
        for entry in report['errors']:
            print(f"- {entry['relative_path']} ({entry['reason']})")
        return 1

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
