# Contributing to DxTonia Web

Thank you for your interest in contributing to DxTonia Web!

## Local Setup

1. Create and activate a Python virtual environment:

   ```bash
   python3 -m venv venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   ```

2. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

3. Configure your local environment:

   ```bash
   cp .env.local.example .env
   ```

   Update the paths in `.env` and set a strong local `SECRET_KEY`. The runtime directories (`instance/`, `uploads/`, `outputs/`) and SQLite database are created automatically on first startup.

## Running Checks

Before opening a pull request, run the verification suite:

```bash
python scripts/verify_app.py
```

If you modified shell scripts, also check syntax:

```bash
bash -n scripts/dev_stack.sh scripts/app_control.sh
```

## Branch and Pull Request Guidelines

- Create a feature or fix branch from `main`.
- Keep changes focused and include automated tests under `tests/` when changing application behavior.
- Update documentation (such as `README.md`) when adding or changing configuration variables, CLI scripts, or workflow steps.

## What Never to Commit

Do not commit any of the following:

- `.env` files or secrets/API keys
- Local databases or backups (`instance/`, `backups/`, `*.sqlite3`, `*.db`)
- Patient or sample videos (`uploads/`, `outputs/`, `*.mp4`, `*.avi`, `*.mov`, `*.m4v`)
- Trained model weights (`models/`, `*.pkl`, `*.pt`, `*.caffemodel`)
- Coverage reports or temporary runtime files (`.coverage`, `.run/`)
