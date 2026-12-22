from app import create_app
from app.services.workflow_service import execute_workflow_step
from config import Config


def ping_job():
    return 'ok'


def sleep_job(seconds):
    import time

    time.sleep(seconds)
    return seconds


def run_workflow_step_job(username, project_name, step_name, job_id=None):
    app = create_app(Config)
    with app.app_context():
        return execute_workflow_step(username, project_name, step_name, job_id=job_id)
