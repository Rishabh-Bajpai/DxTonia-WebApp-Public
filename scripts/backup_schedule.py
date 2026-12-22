#!/usr/bin/env python

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import create_app
from config import Config


def normalize_daily_time(hour: int, minute: int) -> tuple[int, int]:
    return max(0, min(23, int(hour))), max(0, min(59, int(minute)))


def get_schedule_log_path(app_config: dict) -> Path:
    configured_path = app_config.get('BACKUP_SCHEDULE_LOG_PATH')
    if configured_path:
        return Path(configured_path)
    return REPO_ROOT / '.run' / 'backup-schedule.log'


def build_cron_entry(app_config: dict, *, conda_env: str | None = None, python_bin: str | None = None) -> str:
    hour, minute = normalize_daily_time(
        app_config.get('BACKUP_SCHEDULE_HOUR', 2),
        app_config.get('BACKUP_SCHEDULE_MINUTE', 0),
    )
    log_path = get_schedule_log_path(app_config)
    py_exec = python_bin or ('python' if conda_env else sys.executable)
    if conda_env:
        return (
            f'{minute} {hour} * * * /bin/bash -lc '
            f'\'mkdir -p "$(dirname "{log_path}")" && cd "{REPO_ROOT}" && '
            f'source "$(conda info --base)/etc/profile.d/conda.sh" && '
            f'conda activate "{conda_env}" && '
            f'{py_exec} scripts/backup_data.py >> "{log_path}" 2>&1\''
        )
    return (
        f'{minute} {hour} * * * mkdir -p "{log_path.parent}" && cd "{REPO_ROOT}" && '
        f'"{py_exec}" scripts/backup_data.py >> "{log_path}" 2>&1'
    )


def build_systemd_service(app_config: dict, *, conda_env: str | None = None, python_bin: str | None = None) -> str:
    py_exec = python_bin or ('python' if conda_env else sys.executable)
    if conda_env:
        exec_start = (
            'ExecStart=/bin/bash -lc '
            f'\'source "$(conda info --base)/etc/profile.d/conda.sh" && '
            f'conda activate "{conda_env}" && '
            f'cd "{REPO_ROOT}" && {py_exec} scripts/backup_data.py\''
        )
    else:
        exec_start = f'ExecStart="{py_exec}" "{REPO_ROOT}/scripts/backup_data.py"'
    return '\n'.join([
        '[Unit]',
        'Description=DxTonia scheduled backup',
        '',
        '[Service]',
        'Type=oneshot',
        f'WorkingDirectory={REPO_ROOT}',
        exec_start,
    ])


def build_systemd_timer(app_config: dict) -> str:
    hour, minute = normalize_daily_time(
        app_config.get('BACKUP_SCHEDULE_HOUR', 2),
        app_config.get('BACKUP_SCHEDULE_MINUTE', 0),
    )
    return '\n'.join([
        '[Unit]',
        'Description=Run DxTonia scheduled backup daily',
        '',
        '[Timer]',
        f'OnCalendar=*-*-* {hour:02d}:{minute:02d}:00',
        'Persistent=true',
        '',
        '[Install]',
        'WantedBy=timers.target',
    ])


def build_schedule_summary(app_config: dict) -> dict:
    hour, minute = normalize_daily_time(
        app_config.get('BACKUP_SCHEDULE_HOUR', 2),
        app_config.get('BACKUP_SCHEDULE_MINUTE', 0),
    )
    return {
        'enabled': bool(app_config.get('BACKUP_SCHEDULE_ENABLED')),
        'hour': hour,
        'minute': minute,
        'time_label': f'{hour:02d}:{minute:02d}',
    }


def main() -> int:
    parser = argparse.ArgumentParser(description='Render DxTonia backup schedule definitions for cron or systemd timers.')
    parser.add_argument('--format', choices=('all', 'cron', 'systemd-service', 'systemd-timer'), default='all')
    parser.add_argument('--conda-env', default=None, help='Optional Conda environment to activate for the scheduled backup command.')
    parser.add_argument('--python-bin', default=None, help='Python executable to run scripts/backup_data.py (defaults to current interpreter).')
    args = parser.parse_args()

    app = create_app(Config)
    with app.app_context():
        schedule = build_schedule_summary(app.config)
        cron_entry = build_cron_entry(app.config, conda_env=args.conda_env, python_bin=args.python_bin)
        service_unit = build_systemd_service(app.config, conda_env=args.conda_env, python_bin=args.python_bin)
        timer_unit = build_systemd_timer(app.config)

    if args.format == 'cron':
        print(cron_entry)
        return 0
    if args.format == 'systemd-service':
        print(service_unit)
        return 0
    if args.format == 'systemd-timer':
        print(timer_unit)
        return 0

    print(f"Schedule enabled in config: {'yes' if schedule['enabled'] else 'no'}")
    print(f"Daily backup time: {schedule['time_label']}")
    print()
    print('# Cron entry')
    print(cron_entry)
    print()
    print('# dxtonia-backup.service')
    print(service_unit)
    print()
    print('# dxtonia-backup.timer')
    print(timer_unit)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
