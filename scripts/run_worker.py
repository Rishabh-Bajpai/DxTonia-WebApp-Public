#!/usr/bin/env python

from __future__ import annotations

import sys
from pathlib import Path

from rq import Worker

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import create_app
from app.queue import create_redis_connection
from config import Config


def main() -> int:
    app = create_app(Config)
    with app.app_context():
        queue_name = app.config['RQ_QUEUE_NAME']
        connection = create_redis_connection(app.config['REDIS_URL'])

    worker = Worker([queue_name], connection=connection)
    worker.work()

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
