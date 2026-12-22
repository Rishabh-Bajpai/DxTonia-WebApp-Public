import json
import os

from rq import get_current_job

from app import monitoring
from app.services.project_service import ProjectService
from app.services.video_service import VideoService

WORKFLOW_STEPS = (
    {'key': 'rotation', 'endpoint': 'correction'},
    {'key': 'keypoints', 'endpoint': 'keypoints'},
    {'key': 'tracking', 'endpoint': 'tracking'},
    {'key': 'smoothing', 'endpoint': 'smoothing'},
    {'key': 'dystonia', 'endpoint': 'dystonia'},
)
WORKFLOW_STEP_KEYS = tuple(step['key'] for step in WORKFLOW_STEPS)


def classify_workflow_error(message):
    lowered = (message or '').lower()

    if any(token in lowered for token in ('missing', 'not found', 'no data', 'no file', 'invalid', 'empty', 'upload')):
        return {
            'category': 'user_fixable',
            'next_action': 'Review project inputs or rerun the required earlier step.'
        }

    if any(token in lowered for token in ('timeout', 'tempor', 'connection', 'resource', 'busy', 'i/o', 'permission', 'lock')):
        return {
            'category': 'transient_system',
            'next_action': 'Retry the step. If it repeats, inspect server resources and logs.'
        }

    return {
        'category': 'hard_failure',
        'next_action': 'Inspect the traceback or service logs before retrying.'
    }


def sanitize_workflow_message(message, outputs_dir=None):
    sanitized = (message or '').replace(os.getcwd(), '...')
    if outputs_dir:
        sanitized = sanitized.replace(outputs_dir, '.../outputs/user')
    return sanitized


def _is_workflow_error_message(message):
    if not message or message.startswith('RESULT:'):
        return False
    stripped = message.strip()
    lowered = stripped.lower()
    return (
        stripped.startswith(('ERROR:', '- ERROR', 'Error executing', '- Failed '))
        or lowered.startswith(('error:', 'failed:'))
    )


def get_default_workflow_step(workflow_state):
    step_statuses = workflow_state.get('step_statuses') or {}
    for step_key in WORKFLOW_STEP_KEYS:
        status = ProjectService._normalize_workflow_status(step_statuses.get(step_key))
        if status not in ('completed',):
            return step_key
    return None


def get_step_generator(username, project_name, step_name):
    if step_name == 'rotation':
        return VideoService.correct_rotation(username, project_name)

    if step_name == 'keypoints':
        from app.services.kinematics_service import KinematicsService

        return KinematicsService.extract_keypoints(username, project_name)

    if step_name == 'tracking':
        from app.services.kinematics_service import KinematicsService

        return KinematicsService.track_person(username, project_name)

    if step_name == 'smoothing':
        from app.services.kinematics_service import KinematicsService

        return KinematicsService.smooth_tracks(username, project_name)

    if step_name == 'dystonia':
        from app.services.dystonia_service import DystoniaService

        return DystoniaService.analyze_project(username, project_name)

    raise ValueError(f'Unsupported workflow step: {step_name}')


def execute_workflow_step(username, project_name, step_name, job_id=None):
    outputs_dir = ProjectService.get_projects_dir(username)
    current_job = get_current_job()
    worker_name = getattr(current_job, 'worker_name', None)
    effective_job_id = job_id or getattr(current_job, 'id', None)

    started_state = ProjectService.mark_workflow_run_started(
        username,
        project_name,
        step_name,
        job_id=effective_job_id,
        worker_name=worker_name,
    )
    if started_state is None:
        return {
            'status': 'cancelled',
            'step': step_name,
        }

    error_occurred = False
    errors = []
    error_details = []
    parsed_results = None

    try:
        generator = get_step_generator(username, project_name, step_name)
    except Exception as exc:
        clean_message = f'ERROR: Failed to initialize {step_name}: {exc}'
        ProjectService.append_log(username, project_name, clean_message)
        monitoring.capture_exception_with_context(
            exc,
            tags={
                'project': project_name,
                'step': step_name,
                'job_id': effective_job_id,
                'user_storage_key': username,
            },
            contexts={
                'workflow': {
                    'project': project_name,
                    'step': step_name,
                    'job_id': effective_job_id,
                    'phase': 'generator_initialization',
                }
            },
        )
        classification = classify_workflow_error(clean_message)
        ProjectService.finish_workflow_run(
            username,
            project_name,
            step_name,
            'failed',
            errors=[clean_message],
            error_details=[{
                'message': clean_message,
                'category': classification['category'],
                'next_action': classification['next_action'],
            }],
            job_id=effective_job_id,
        )
        raise

    try:
        for message in generator:
            clean_message = sanitize_workflow_message(message, outputs_dir=outputs_dir)

            if not message.startswith('RESULT:'):
                ProjectService.append_log(username, project_name, clean_message)

            if _is_workflow_error_message(message):
                error_occurred = True
                errors.append(clean_message)
                classification = classify_workflow_error(clean_message)
                error_details.append({
                    'message': clean_message,
                    'category': classification['category'],
                    'next_action': classification['next_action']
                })

            if message.startswith('RESULT:'):
                try:
                    parsed_results = json.loads(message.replace('RESULT:', '', 1))
                except Exception:
                    parsed_results = None
    except Exception as exc:
        error_occurred = True
        clean_message = f'ERROR: Unhandled {step_name} failure: {exc}'
        ProjectService.append_log(username, project_name, clean_message)
        monitoring.capture_exception_with_context(
            exc,
            tags={
                'project': project_name,
                'step': step_name,
                'job_id': effective_job_id,
                'user_storage_key': username,
            },
            contexts={
                'workflow': {
                    'project': project_name,
                    'step': step_name,
                    'job_id': effective_job_id,
                    'phase': 'generator_execution',
                }
            },
        )
        errors.append(clean_message)
        classification = classify_workflow_error(clean_message)
        error_details.append({
            'message': clean_message,
            'category': classification['category'],
            'next_action': classification['next_action']
        })
    except BaseException as exc:
        clean_message = f'ERROR: Workflow step {step_name} aborted unexpectedly: {type(exc).__name__}'
        try:
            ProjectService.append_log(username, project_name, clean_message)
        except Exception:
            pass
        classification = classify_workflow_error(clean_message)
        try:
            ProjectService.finish_workflow_run(
                username,
                project_name,
                step_name,
                'failed',
                errors=[clean_message],
                error_details=[{
                    'message': clean_message,
                    'category': classification['category'],
                    'next_action': classification['next_action'],
                }],
                job_id=effective_job_id,
            )
        except Exception:
            pass
        raise

    if not error_occurred:
        ProjectService.update_last_step(username, project_name, step_name)
        ProjectService.finish_workflow_run(
            username,
            project_name,
            step_name,
            'completed',
            errors=[],
            error_details=[],
            job_id=effective_job_id,
        )
        return {
            'status': 'completed',
            'step': step_name,
            'result_count': len(parsed_results or []),
        }

    ProjectService.finish_workflow_run(
        username,
        project_name,
        step_name,
        'failed',
        errors=errors,
        error_details=error_details,
        job_id=effective_job_id,
    )
    return {
        'status': 'failed',
        'step': step_name,
        'errors': errors,
        'error_details': error_details,
    }
