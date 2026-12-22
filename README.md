# DxTonia Web

A web-based application for analyzing leg dystonia from motion videos using OpenPose skeleton tracking and machine learning models.

## Overview

DxTonia Web is a multi-user Flask web application that performs automated leg dystonia detection analysis. Users can upload leg movement videos, and the application processes them through a multi-step pipeline:

1. **Video Rotation Correction** - Fixes rotated video files
2. **Keypoint Extraction** - Uses OpenPose to detect body keypoints
3. **Patient Tracking** - Tracks individuals across video frames
4. **Motion Smoothing** - Smooths noisy skeleton trajectories
5. **Dystonia Analysis** - Uses ML models to predict dystonia presence

## Software Architecture

```mermaid
flowchart LR
    U[User Browser] -->|HTTP requests| F[Flask Web App]
    F -->|Render pages| T[HTML Templates]
    F -->|Auth and session checks| DB[(SQLite Database)]
    F -->|Project state, uploads, outputs| FS[(Per-user Project Storage)]
    F -->|Enqueue workflow jobs| R[(Redis / RQ Queue)]

    R -->|Background job pickup| W[RQ Worker]
    W -->|Run workflow steps| VS[Video Service]
    W -->|Run workflow steps| KS[Kinematics Service]
    W -->|Run workflow steps| DS[Dystonia Service]

    VS -->|Rotation correction| FS
    KS -->|Keypoints, tracking, smoothing| FS
    DS -->|CSV results and summaries| FS

    F -->|Admin metrics and recovery controls| A[Admin Dashboard]
    F -. optional monitoring .-> S[Sentry]
    W -. optional monitoring .-> S
```

The web app handles authentication, page rendering, project management, and background job management. Long-running video analysis runs in background RQ workers, while per-user storage keeps uploads, intermediate artifacts, logs, and final results isolated by account.

## Features

- **Multi-user support** with isolated project directories per user
- **Secure session-based authentication** with login/logout
- **Automated workflow** - Runs the processing steps in sequence
- **Background workflow jobs** - Unified workflow steps run through RQ workers backed by Redis
- **Admin operations dashboard** - Separate admin-only view across all users, projects, workflow state, and logs
- **Visualization** - View skeleton overlays and smoothing plots
- **CSV results export** - Download analysis results for each video
- **Project management** - Create, view, and delete projects

## Tech Stack

- **Backend**: Flask (Python)
- **Computer Vision**: OpenCV, OpenPose
- **Machine Learning**: scikit-learn, XGBoost
- **Data Processing**: NumPy, Pandas
- **Visualization**: Matplotlib

## Installation

### Prerequisites

- Python **3.10-3.11** (required for `scikit-learn==1.2.2` compatibility with the pickled `HOCmodel` weights)
- pip
- Docker / Docker Compose (for running Redis with `./scripts/dev_stack.sh up`)

### Setup

1. **Clone the repository**

   ```bash
   git clone <repository-url>
   cd DxTonia-WebApp-Public
   ```

2. **Create a virtual environment** (recommended)

   ```bash
   python -m venv venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   ```

3. **Install dependencies**

   ```bash
   pip install -r requirements.txt
   ```

### Required System Dependencies

- **FFmpeg** - For video rotation and processing
- **ExifTool** - For extracting video metadata (rotation angles)

   On Ubuntu/Debian:

   ```bash
   sudo apt-get install ffmpeg exiftool
   ```

   On macOS:

   ```bash
   brew install ffmpeg exiftool
   ```

   On Windows:
   - Download from https://ffmpeg.org/download.html
   - Download from https://exiftool.org/

### Optional: OpenPose Installation

OpenPose is required for skeleton extraction. It is not bundled with this repository because of its size and native build dependencies.

Build or install OpenPose separately, then make it discoverable using one of these options:

1. Place your checkout/build at `openpose_src/openpose` (or `openpose/`) relative to the project root, containing `build/examples/openpose/openpose.bin`.
2. Set `DXTONIA_OPENPOSE_SEARCH_DIRS` in `.env` to a comma-separated list of directories containing your OpenPose build.
3. Ensure `openpose.bin` is available on your `PATH`.

### Machine Learning Model Weights (`models/HOCmodel/`)

Trained ML model weights are not committed to this repository. To run the final dystonia classification step, place the following five pickle files in `models/HOCmodel/` (or point `DXTONIA_MODELS_FOLDER` / `DXTONIA_HOC_MODEL_DIR` to their location):

- `first_3.pkl`
- `second_3.pkl`
- `third_3.pkl`
- `fourth_3.pkl`
- `fifth_3.pkl`

If you override `DXTONIA_MODELS_FOLDER`, the app looks under `<DXTONIA_MODELS_FOLDER>/HOCmodel` unless `DXTONIA_HOC_MODEL_DIR` is set explicitly.

#### Optional Severity Estimation Plugin

The dystonia severity estimation plugin is currently **under review** and is not bundled in this public repository yet. By default, dystonia-negative videos report a severity score of `0.0` and dystonia-positive videos report `Unavailable`. To attach a custom severity predictor, set `DXTONIA_SEVERITY_PREDICTOR` to `module.path:ClassName` (an object implementing `predict_from_xy(x_video, y_video) -> float`) and optionally set `DXTONIA_SEVERITY_MODEL_PATH`.

## Usage

### Starting the Application

Copy the local environment template and configure it before first run:

```bash
cp .env.local.example .env
```

Update the paths in `.env` and set a strong `SECRET_KEY`. The SQLite database (`instance/dxtonia.sqlite3`) and runtime folders (`uploads/`, `outputs/`) are created automatically on first startup.

Start the full local stack with one command:

```bash
./scripts/dev_stack.sh up
```

This starts:

- Redis via `docker compose`
- the Flask web app on `http://localhost:5000`
- the RQ worker for background jobs

`up` and `restart` keep the Flask app attached to your current terminal, so you can watch the live `python run.py` output directly. Use `Ctrl+C` in that terminal to stop the full stack cleanly.

Useful commands:

```bash
./scripts/dev_stack.sh status
./scripts/dev_stack.sh down
./scripts/dev_stack.sh restart
```

An optional full Docker profile (Redis + Flask web app + RQ worker on an isolated bridge network) is also included:

```bash
docker compose --profile full up --build
```

> **Privacy note:** Upload **face-blurred videos** (for example, preprocessed with SecurePose) when working with clinical or identifiable recordings. This repository does not perform automatic face blurring.

`scripts/dev_stack.sh` automatically detects your Python environment in this order:

1. `DXTONIA_PYTHON_BIN` (explicit path to a Python executable)
2. `DXTONIA_CONDA_ENV` (explicit Conda environment name)
3. `.venv/bin/python` or `venv/bin/python` in the repo root
4. Active `$VIRTUAL_ENV/bin/python`
5. Conda environment named `dxtonia` (if Conda is installed and that environment exists)
6. `python3` on `PATH`

Examples:

```bash
DXTONIA_PYTHON_BIN=/path/to/venv/bin/python ./scripts/dev_stack.sh up
DXTONIA_CONDA_ENV=my-env ./scripts/dev_stack.sh up
```

The application will start on `http://localhost:5000`

### Accessing the Application

1. Open your browser and navigate to `http://localhost:5000`
2. **Login**: Create an account or sign in with your email and password
3. **User app**: Non-admin users land on the project manager and use the DxTonia workflow normally
4. **Admin app**: Admin users land on `/admin`, a separate dashboard for operational monitoring
5. **Create Project**: Click "+ New Project" to create a new analysis project
6. **Upload Videos**: Upload leg movement video files (MP4, MOV, AVI, M4V)
7. **Process**: Go through the processing steps (Rotation → Keypoints → Tracking → Smoothing → Analysis)
8. **View Results**: Check analysis results and download CSV files

### Admin Panel

The application includes a separate admin dashboard at `/admin`.

- Admins do not use the normal project manager as their default landing page.
- The admin dashboard shows all users and all projects in one place.
- The admin dashboard highlights threshold-based operational alerts for queue backlog, queued jobs that are not starting, and repeated workflow failures.
- Recent admin backup create/restore actions are persisted under `instance/admin-backup-activity.json`, so the dashboard history survives app restarts.
- Each admin project detail page exposes internal operational data, including:
  - workflow state
  - run history
  - active job metadata
  - logs
  - artifact presence
  - internal failure details
  - recent failure timeline merged from retained and archived workflow history
- Admin project detail pages also include workflow recovery controls to:
  - cancel a queued or running job
  - requeue the current workflow step
  - clear stale workflow state after a queue job disappears
- Workflow lifecycle and admin recovery actions emit single-line JSON operational logs with correlation fields such as `project`, `step`, `job_id`, `user_storage_key`, and `admin_email` when applicable.
- Optional Sentry monitoring can be enabled for centralized workflow and operational error reporting with the same correlation fields.
- End users do not see those internal failure details in the normal workflow UI.

To grant admin access, add one or more emails to `DXTONIA_ADMIN_EMAILS` in `.env`:

```env
DXTONIA_ADMIN_EMAILS=admin@example.com,second-admin@example.com
```

After changing admin emails:

1. Restart the Flask app.
2. Log out and log back in.

The configured users will then be able to access `/admin`.

A matching email alone never creates an administrator by default
(`DXTONIA_ADMIN_EMAIL_AUTO_GRANT=false`): the account registers as a regular
user, and an operator with host access must provision the pre-existing account
explicitly:

```bash
python scripts/grant_admin.py admin@example.com
```

For isolated local development convenience, you may explicitly set
`DXTONIA_ADMIN_EMAIL_AUTO_GRANT=true` in `.env`.

### Monitoring

Sentry is optional. If `DXTONIA_SENTRY_DSN` is unset, the app and worker run without external monitoring.

To enable Sentry:

```env
DXTONIA_SENTRY_DSN=https://examplePublicKey@o0.ingest.sentry.io/1
DXTONIA_SENTRY_ENVIRONMENT=local
DXTONIA_SENTRY_TRACES_SAMPLE_RATE=0.0
```

Current hooks include:

- failed workflow runs
- workflow enqueue and stop-job exceptions
- workflow generator initialization/execution exceptions in workers
- admin workflow recovery actions as monitoring breadcrumbs
- threshold-crossing operational alerts from the admin dashboard with cooldown-based deduping

Captured monitoring context includes fields such as `project`, `step`, `job_id`, `user_storage_key`, and `admin_email` where applicable.

Admin alert thresholds are configurable through `.env`:

```env
DXTONIA_OPERATIONAL_ALERT_QUEUE_DEPTH_WARNING=5
DXTONIA_OPERATIONAL_ALERT_QUEUE_DEPTH_CRITICAL=10
DXTONIA_OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_WARNING_SECONDS=900
DXTONIA_OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_CRITICAL_SECONDS=1800
DXTONIA_OPERATIONAL_ALERT_RECENT_FAILURE_WINDOW_SECONDS=3600
DXTONIA_OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_WARNING=3
DXTONIA_OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_CRITICAL=5
DXTONIA_OPERATIONAL_ALERT_NOTIFICATION_COOLDOWN_SECONDS=900
```

Set these lower for a small local test stack if you want alerts to surface quickly during development.

### Local Ops Runbook

Use this when operating the local multi-user stack day to day.

#### Queue backlog alert

Symptoms:

- `/admin` shows a queue backlog warning or critical alert
- `Queue Health` shows queue depth growing instead of draining
- projects remain queued for longer than the configured oldest-queued threshold

What to do:

1. Confirm Redis and the worker are running:

   ```bash
   ./scripts/dev_stack.sh status
   ```

2. Open `/admin` and inspect:
   - `Queue Health`
   - `Active Workflow Jobs`
   - `Recently Updated Projects`

3. If the worker is down or unhealthy, restart the stack:

   ```bash
   ./scripts/dev_stack.sh restart
   ```

4. Recheck whether queued jobs begin moving to `running`.

If the queue depth keeps growing after restart, inspect affected projects from `/admin` and look for repeated failures or stale state.

#### Stale workflow state

Symptoms:

- an admin project detail page shows stale or blocked workflow state
- a project appears active, but no live queue job exists
- the recovery panel recommends clearing stale workflow state

What to do:

1. Open the project from `/admin`.
2. Read the `Workflow Recovery` summary:
   - `Queue State`
   - `Observed Queue Status`
   - `Recovery Target`
3. If the page indicates a live queued or running job, use `Cancel Job` first.
4. If the page indicates stale blocked state with no live queue job, use `Clear Stale Run`.
5. After stale state is cleared, use `Requeue Step` only if the recovery panel says the project is clear to continue.

Do not clear stale state while a live queued or running job still exists.

#### Repeated failure alert

Symptoms:

- `/admin` shows `Failures are repeating`
- `Recent Failures` keeps showing the same step/project pattern

What to do:

1. Open the relevant project from the alert or `Recent Failures` panel.
2. Review:
   - `Recent Failure Timeline`
   - `Run History`
   - `Recent Logs`
   - `Results Validation` and artifact presence if output generation is involved
3. Decide whether the issue is:
   - data-specific: one project or one uploaded video is bad
   - environment-specific: worker, Redis, missing dependency, disk/quota, or config issue
4. If the failure was caused by transient local state and the project is now clear, use `Requeue Step` from the admin detail page.
5. If multiple projects are failing at the same step, treat it as an environment issue first and restart/check dependencies before requeueing everything.

#### Restart procedure

For the normal local stack:

```bash
./scripts/dev_stack.sh restart
```

This restarts:

- Redis via `docker compose`
- the RQ worker
- the Flask web app, with live `python run.py` output attached to your terminal

For a clean stop/start cycle:

```bash
./scripts/dev_stack.sh down
./scripts/dev_stack.sh up
```

After restart:

1. verify the stack is healthy with `./scripts/dev_stack.sh status`
2. refresh `/admin`
3. confirm queue depth is falling and affected projects are either idle, running, or ready for explicit requeue

### Backups and Restore

The first backup implementation is a manual script that copies the full local app state:

- SQLite database
- `instance/`
- `uploads/`
- `outputs/`

Backups are written into timestamped directories under the configured backup root and include a `manifest.json` file describing the captured paths.

Default backup settings:

```env
DXTONIA_BACKUP_ROOT=./backups
DXTONIA_BACKUP_RETENTION_COUNT=7
DXTONIA_BACKUP_NAME_PREFIX=dxtonia-backup
DXTONIA_BACKUP_SCHEDULE_ENABLED=false
DXTONIA_BACKUP_SCHEDULE_HOUR=2
DXTONIA_BACKUP_SCHEDULE_MINUTE=0
```

Create a backup manually:

```bash
python scripts/backup_data.py
```

Admins can also create backups directly from `/admin` in the `Backup Operations` panel.
The admin view also shows per-backup size, captured roots, and manifest view/download links.

Optional overrides for a single run:

```bash
python scripts/backup_data.py --backup-root /some/other/path --keep-last 5 --name-prefix local-dxtonia
```

The script will:

- create a timestamped backup directory
- copy the configured data roots
- create a SQLite-safe database backup copy
- write `manifest.json`
- prune older backups beyond the configured keep-last count

#### Scheduled backups

Scheduled backups remain optional and use the same `python scripts/backup_data.py` entrypoint as the manual flow.

Configuration:

```env
DXTONIA_BACKUP_SCHEDULE_ENABLED=true
DXTONIA_BACKUP_SCHEDULE_HOUR=2
DXTONIA_BACKUP_SCHEDULE_MINUTE=0
DXTONIA_BACKUP_SCHEDULE_MAX_AGE_SECONDS=129600
```

Render ready-to-install schedule definitions from the active app config:

```bash
python scripts/backup_schedule.py
```

Render only the cron entry:

```bash
python scripts/backup_schedule.py --format cron
```

Render only the systemd units:

```bash
python scripts/backup_schedule.py --format systemd-service
python scripts/backup_schedule.py --format systemd-timer
```

Recommended cron installation for a local deployment:

1. Copy the output of `python scripts/backup_schedule.py --format cron`.
2. Install it with `crontab -e` for the same user that runs the app.
3. Confirm that `.run/backup-schedule.log` starts receiving backup output after the next scheduled run.

Recommended systemd timer installation for a local deployment:

1. Write the rendered service to `~/.config/systemd/user/dxtonia-backup.service`.
2. Write the rendered timer to `~/.config/systemd/user/dxtonia-backup.timer`.
3. Reload and enable the timer:

   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now dxtonia-backup.timer
   systemctl --user status dxtonia-backup.timer
   ```

4. Review logs with:

   ```bash
   journalctl --user -u dxtonia-backup.service --since today
   ```

The admin dashboard shows the configured daily backup time and whether scheduled backups are currently enabled.
It also shows recent backup activity derived from manifests plus the latest scheduler log excerpt from `DXTONIA_BACKUP_SCHEDULE_LOG_PATH` so operators can confirm scheduled runs are landing.
The scheduler log panel labels the latest detected scheduled run as `success`, `failure`, or `unknown` based on the most recent backup/log output.
When scheduling is enabled, `/admin` also warns if no successful scheduled run has been detected yet or if the latest successful scheduler log entry is older than `DXTONIA_BACKUP_SCHEDULE_MAX_AGE_SECONDS`.
Manual backup creation and restore actions are also listed in `/admin` so operators can see recent admin-driven recovery activity alongside the scheduler status.

#### Restore procedure

Use the restore helper for the first restore pass.

1. Stop the local stack:

   ```bash
   ./scripts/dev_stack.sh down
   ```

2. Choose either the exact timestamped backup directory, or pass `DXTONIA_BACKUP_ROOT` to automatically use the latest backup.
3. Preview the restore plan:

   ```bash
   python scripts/restore_data.py /path/to/backup-dir --dry-run
   ```

   Example using the configured backup root:

   ```bash
   python scripts/restore_data.py /path/to/backups --dry-run
   ```

4. Run the actual restore after confirming the target backup and stopping the stack:

   ```bash
   python scripts/restore_data.py /path/to/backup-dir --force
   ```

   The same restore action is also available from `/admin` in the `Backup Operations` panel. The UI requires typing the exact backup name and explicitly confirming that the stack is stopped and live data will be overwritten.

   This restores:
   - `database/dxtonia.sqlite3` -> configured `DATABASE_PATH`
   - `instance/` -> configured `INSTANCE_FOLDER`
   - `uploads/` -> configured `UPLOAD_FOLDER`
   - `outputs/` -> configured `OUTPUT_FOLDER`

5. Start the stack again:

   ```bash
   ./scripts/dev_stack.sh up
   ```

6. Validate the restore manually:
   - log in with a known account
   - confirm projects appear on `/`
   - confirm `/admin` loads for an admin user
   - open at least one project and one results page
   - confirm uploaded videos and project artifacts are present where expected

The restore helper overwrites live data only when `--force` is passed. Always stop the stack first.

#### Manual restore drill

Use this for the current monthly restore drill until scheduled automation exists.

1. Create a fresh backup from the live local stack.
2. Stop the stack:

   ```bash
   ./scripts/dev_stack.sh down
   ```

3. Run a dry-run restore against the target backup and confirm the planned replacements:

   ```bash
   python scripts/restore_data.py /path/to/backup-dir --dry-run
   ```

4. Perform the real restore:

   ```bash
   python scripts/restore_data.py /path/to/backup-dir --force
   ```

5. Start the stack again:

   ```bash
   ./scripts/dev_stack.sh up
   ```

6. Record the restore start/end time and whether each validation check passed:
   - admin login succeeds
   - normal user login succeeds
   - expected projects are present
   - uploaded videos exist
   - outputs/results open successfully
   - `/admin` queue/dashboard loads
   - worker reconnects and can start a test job if needed

7. Keep the drill notes with the backup name used, restore duration, failed checks, and follow-up actions. This is the current manual source of recovery-time evidence until formal RTO/RPO tracking is added.

Latest validated drill:

- Date: `2026-03-30`
- Backup used: `dxtonia-backup-20260330T225723Z`
- Drill type: isolated local restore rehearsal against a temporary app workspace using the live backup and restore helpers
- Dry-run plan matched all expected restore roots: `instance`, `uploads`, `outputs`, `database`
- Restore result: all four roots restored successfully
- Observed file-copy restore phase: `0.001s`
- Validation checks passed:
  - restored SQLite state removed the post-backup test user and returned the database to the original two users
  - restored upload content returned from `mutated-upload` to `original-upload`
  - restored output content returned from the mutated CSV to the original CSV payload
  - restored instance content returned from `mutated-instance` to `original-instance`

Practical recovery note:

- Current local RPO is still bounded by the age of the most recent successful backup.
- The observed `0.001s` restore time only covers the scripted file replacement phase on a very small representative dataset. Real operator-facing RTO will be dominated by stack stop/start time, dataset size, and manual validation, so it should be re-measured again on a production-sized backup before setting a formal SLA.

### Health Checks

The app exposes two unauthenticated operational endpoints:

- `GET /health` for a simple liveness check
- `GET /ready` for readiness checks against local app dependencies

`/ready` always checks database readiness. Redis is reported as an optional dependency by default and can be made required by setting:

```env
DXTONIA_HEALTHCHECK_REDIS_REQUIRED=true
```

When Redis is required and unavailable, `/ready` returns HTTP `503`.

### API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/` | GET | List user's projects (requires login) |
| `/login` | GET/POST | Login page and authenticate user |
| `/logout` | POST | Logout current user (CSRF-protected) |
| `/health` | GET | Liveness endpoint for process health |
| `/ready` | GET | Readiness endpoint for database and optional Redis checks |
| `/admin` | GET | Admin-only dashboard across all users and projects |
| `/admin/users/<user_id>/projects/<name>` | GET | Admin-only project inspection view |
| `/admin/users/<user_id>/projects/<name>/workflow/cancel` | POST | Admin-only cancel for a queued/running workflow job |
| `/admin/users/<user_id>/projects/<name>/workflow/requeue` | POST | Admin-only requeue of the current workflow step |
| `/admin/users/<user_id>/projects/<name>/workflow/clear-stale` | POST | Admin-only clear of stale workflow state |
| `/create_project` | POST | Create a new project |
| `/project/<name>/` | GET | Project dashboard |
| `/project/<name>/manage` | GET | Manage videos (upload/delete) |
| `/project/<name>/upload` | POST | Upload video files |
| `/project/<name>/delete` | POST | Delete project |
| `/project/<name>/delete_video/<filename>` | POST | Delete a video |
| `/project/<name>/process/*` | GET | Retired legacy step endpoints (redirect or HTTP 410) |
| `/project/<name>/workflow/start` | POST | Queue the next workflow step in Redis/RQ |
| `/project/<name>/intervention/status` | GET | Poll persisted workflow/job state |
| `/project/<name>/viz/*` | GET | Visualization endpoints |
| `/project/<name>/results` | GET | View analysis results |
| `/project/<name>/download_results` | GET | Download CSV dystonia assessment results |
| `/project/<name>/download_results_pdf` | GET | Download PDF dystonia assessment report |
| `/project/<name>/download_kinematics` | GET | Download tracked leg kinematics CSV for the selected subject(s) |
| `/account/delete-data` | POST | Self-service deletion of all projects, uploads, and outputs for the signed-in user |
| `/account/delete` | POST | Self-service deletion of a non-admin account and all associated data |

## Project Structure

```
DxTonia-WebApp-Public/
├── app/                    # Flask application code
│   ├── __init__.py        # App factory
│   ├── routes.py          # Route definitions
│   ├── services/          # Business logic services
│   │   ├── project_service.py
│   │   ├── video_service.py
│   │   ├── kinematics_service.py
│   │   ├── dystonia_service.py
│   │   └── visualization_service.py
│   ├── static/            # Static files (CSS, JS)
│   └── templates/         # HTML templates
├── models/                # Machine learning models (not committed)
│   └── HOCmodel/          # Trained ML model weights (.pkl)
├── outputs/               # User project outputs (created at runtime)
│   ├── <username>/        # Isolated project directories per user
│   │   └── <project_name>/
│   │       ├── videos/    # Uploaded videos
│   │       ├── processed_videos/    # Rotation-corrected videos
│   │       ├── openpose_videos/      # OpenPose output
│   │       ├── data/      # Analysis data
│   │       ├── results/   # Analysis results
│   │       └── logs.txt   # Processing logs
├── uploads/              # Temporary upload storage (created at runtime)
├── backups/              # Default backup root (created at runtime)
├── config.py             # Application configuration
├── run.py                # Application entry point
├── requirements.txt      # Python dependencies
├── scripts/              # Operational and helper scripts
├── tests/                # Automated test suite
├── CONTRIBUTING.md       # Contributor guidelines
├── SECURITY.md           # Security policy and hardening notes
├── LICENSE               # MIT License
└── README.md             # This file
```

## Workflow Steps

1. **Upload Videos**: Upload leg movement videos (MP4, MOV, AVI, M4V)
2. **Rotation Correction**: Automatically corrects rotated videos
3. **Keypoint Extraction**: OpenPose extracts body keypoints
4. **Tracking**: Tracks patient across frames
5. **Smoothing**: Smooths noisy skeleton data
6. **Dystonia Analysis**: ML models predict dystonia presence
7. **Results**: View predictions and confidence levels

## Multi-User Isolation

The application implements strict user isolation:

- Each user has their own project directory in `outputs/<username>/`
- Users cannot see or access other users' projects
- Session-based authentication ensures user context is maintained

Run the automated isolation test to verify separate users only see their own projects:

```bash
python -m unittest tests.test_multi_user_isolation
```

Run the smoke verification suite before deployment changes:

```bash
python scripts/verify_app.py
```

Generate a measured coverage report for the Flask app:

```bash
python -m coverage run -m unittest discover -s tests -p "test_*.py"
python -m coverage report -m
```

### Deployment Profiles

Use a separate `.env` per environment. Tracked environment templates are included for each profile:

- `.env.local.example`
- `.env.staging.example`
- `.env.production.example`

For each environment:

1. Copy the matching template to `.env` on that host.
2. Set a unique `SECRET_KEY`.
3. Keep `DXTONIA_UPLOAD_FOLDER`, `DXTONIA_OUTPUT_FOLDER`, `DXTONIA_INSTANCE_FOLDER`, `DXTONIA_DATABASE_PATH`, and `DXTONIA_BACKUP_ROOT` isolated per environment.
4. Keep `DXTONIA_REDIS_URL` and `DXTONIA_RQ_QUEUE_NAME` isolated per environment.
5. Restart the web app and worker after changing `.env`.

Minimum rule:

- local, staging, and production must never share the same SQLite file, upload root, output root, instance directory, backup root, or Redis queue name.

Suggested deployment sequence:

1. Prepare the target host with the correct `.env` profile.
2. Run `python scripts/verify_app.py` before deployment.
3. Start or restart Redis, the worker, and the Flask app.
4. Confirm `GET /health` returns `200`.
5. Confirm `GET /ready` returns `200` on environments where Redis should be available.
6. Log in to `/admin` and confirm queue health, backup status, and recent projects load correctly.

Suggested rollback sequence:

1. Stop the stack.
2. Restore the last known good backup with `python scripts/restore_data.py /path/to/backup-dir --force`.
3. Start the stack again.
4. Re-run `/health`, `/ready`, and one admin login check.

## Configuration

Runtime settings can be managed through `.env`, with defaults defined in `config.py`.

Common settings include:

- `SECRET_KEY`
- `DXTONIA_BASE_DIR`
- `DXTONIA_UPLOAD_FOLDER`
- `DXTONIA_OUTPUT_FOLDER`
- `DXTONIA_MODELS_FOLDER`
- `DXTONIA_HOC_MODEL_DIR`
- `DXTONIA_SEVERITY_MODEL_PATH`
- `DXTONIA_SEVERITY_PREDICTOR`
- `DXTONIA_INSTANCE_FOLDER`
- `DXTONIA_DATABASE_PATH`
- `DXTONIA_SQLALCHEMY_DATABASE_URI`
- `DXTONIA_REDIS_URL`
- `DXTONIA_RQ_QUEUE_NAME`
- `DXTONIA_OPERATIONAL_ALERT_QUEUE_DEPTH_WARNING`
- `DXTONIA_OPERATIONAL_ALERT_QUEUE_DEPTH_CRITICAL`
- `DXTONIA_OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_WARNING_SECONDS`
- `DXTONIA_OPERATIONAL_ALERT_OLDEST_QUEUED_AGE_CRITICAL_SECONDS`
- `DXTONIA_OPERATIONAL_ALERT_RECENT_FAILURE_WINDOW_SECONDS`
- `DXTONIA_OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_WARNING`
- `DXTONIA_OPERATIONAL_ALERT_RECENT_FAILURE_COUNT_CRITICAL`
- `DXTONIA_OPERATIONAL_ALERT_NOTIFICATION_COOLDOWN_SECONDS`
- `DXTONIA_MAX_CONTENT_LENGTH`
- `DXTONIA_MAX_PROJECTS_PER_USER`
- `DXTONIA_MAX_TOTAL_STORAGE_BYTES_PER_USER`
- `DXTONIA_MAX_UPLOAD_BYTES_PER_FILE`
- `DXTONIA_PASSWORD_MIN_LENGTH`
- `DXTONIA_ADMIN_EMAILS`
- `DXTONIA_ADMIN_EMAIL_AUTO_GRANT`
- `DXTONIA_HEALTHCHECK_REDIS_REQUIRED`
- `DXTONIA_CSRF_ENABLED`
- `DXTONIA_SESSION_COOKIE_SECURE`
- `DXTONIA_SESSION_COOKIE_SAMESITE`
- `DXTONIA_PERMANENT_SESSION_LIFETIME_SECONDS`
- `DXTONIA_ENABLE_SECURITY_HEADERS`
- `DXTONIA_SECURITY_HEADERS_HSTS_ENABLED`
- `DXTONIA_SECURITY_HEADERS_CSP`
- `DXTONIA_CORS_ALLOWED_ORIGINS`

If you update `.env`, restart the app so the new values are loaded.

## Security Notes

- Change the `SECRET_KEY` in production
- The application uses session-based authentication
- CSRF validation protects all mutating routes, including workflow actions, admin actions, account updates, uploads, and logout
- Session cookies default to `HttpOnly` with `SameSite=Lax`; enable `DXTONIA_SESSION_COOKIE_SECURE=true` on HTTPS deployments
- Baseline security headers are enabled by default: `Content-Security-Policy`, `X-Frame-Options`, `X-Content-Type-Options`, and `Referrer-Policy`
- CORS is deny-by-default. Do not set `DXTONIA_CORS_ALLOWED_ORIGINS` unless you have an explicit same-app cross-origin integration need.
- If CORS is needed, only exact configured origins are echoed back; wildcard origins are intentionally not supported.
- Enable `DXTONIA_SECURITY_HEADERS_HSTS_ENABLED=true` only when the app is consistently served over HTTPS
- Admin access is controlled by `DXTONIA_ADMIN_EMAILS`; set `DXTONIA_ADMIN_EMAIL_AUTO_GRANT=false` on HTTPS deployments so self-registration can never mint an administrator, then provision the account with `python scripts/grant_admin.py`
- Video processing runs in isolated user directories
- Input validation is performed on file uploads

## Development Mode

Toggle "Developer Mode" in the navbar to enable additional debugging information.

## Reference Implementation & Disclaimer

This repository is provided **solely for research and educational purposes** as a reference implementation illustrating the background web-application code used alongside our paper.

- **No warranties or guarantees:** This software is provided **"as is"**, without warranty of any kind (express or implied), and does not provide any clinical, diagnostic, operational, or security guarantees. It is **not** a certified medical device and should not be used directly for clinical decision-making.
- **Not a drop-in production deployment:** Publishing a fully hardened production codebase is outside the scope of this repository. Anyone who wishes to build or operate their own web application can use this repository as a **reference starting point** and add the security, privacy, compliance, and infrastructure controls appropriate for their environment.
- **Differences from the deployed server:** The original deployed application may differ from this public repository because it includes additional server-side security layers and deployment-specific settings that are not bundled here, including:
  - **Authentication & identity:** This public repo ships with local SQLite email/password authentication (with SHA-256 hashed session tokens). Production deployments may layer external identity providers and SSO (e.g., Zitadel / OAuth 2.0 / OpenID Connect) behind a reverse proxy.
  - **Storage, encryption, & backups:** Built-in scripts provide simple local full backups. Production servers may layer host-level RAID storage, filesystem/disk AES-256 encryption, incremental blob backups, and automated retention/purge policies (such as a 30-day expiration cycle).
  - **Network & edge security:** Production deployments typically place the stack behind TLS termination (e.g., Nginx), rate limiting, WAF/DDoS protection (e.g., Cloudflare), and container/network isolation.
  - **Optional severity model:** The severity estimation plugin/model is currently under review and omitted from this public reference repository.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup instructions, test checks, and pull request guidelines. For security reports and deployment hardening guidance, see [SECURITY.md](SECURITY.md).

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## Contact

For questions or issues, please open a GitHub issue.
