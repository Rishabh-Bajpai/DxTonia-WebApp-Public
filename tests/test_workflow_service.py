import unittest
from types import SimpleNamespace
from unittest.mock import call, patch

from app.services import workflow_service


class WorkflowServiceTests(unittest.TestCase):
    def test_classify_workflow_error_returns_user_fixable_for_input_issues(self):
        result = workflow_service.classify_workflow_error('Missing input upload for project')

        self.assertEqual(
            result,
            {
                'category': 'user_fixable',
                'next_action': 'Review project inputs or rerun the required earlier step.',
            },
        )

    def test_classify_workflow_error_returns_transient_system_for_resource_issues(self):
        result = workflow_service.classify_workflow_error('Connection timeout while worker was busy')

        self.assertEqual(
            result,
            {
                'category': 'transient_system',
                'next_action': 'Retry the step. If it repeats, inspect server resources and logs.',
            },
        )

    def test_classify_workflow_error_returns_hard_failure_when_message_is_unclassified(self):
        result = workflow_service.classify_workflow_error('Unexpected traceback in downstream service')

        self.assertEqual(
            result,
            {
                'category': 'hard_failure',
                'next_action': 'Inspect the traceback or service logs before retrying.',
            },
        )

    def test_sanitize_workflow_message_replaces_cwd_and_outputs_dir(self):
        with patch('app.services.workflow_service.os.getcwd', return_value='/srv/app'):
            message = (
                'Saved /srv/app/tmp/file.txt and '
                '/srv/app/outputs/user_1/project-a/result.json'
            )

            result = workflow_service.sanitize_workflow_message(
                message,
                outputs_dir='/srv/app/outputs',
            )

        self.assertEqual(result, 'Saved .../tmp/file.txt and .../outputs/user_1/project-a/result.json')

    def test_get_default_workflow_step_returns_first_non_completed_step(self):
        workflow_state = {
            'step_statuses': {
                'rotation': 'completed',
                'keypoints': 'running',
                'tracking': 'completed',
            }
        }

        with patch.object(
            workflow_service.ProjectService,
            '_normalize_workflow_status',
            side_effect=lambda status: status,
        ) as mock_normalize:
            result = workflow_service.get_default_workflow_step(workflow_state)

        self.assertEqual(result, 'keypoints')
        self.assertEqual(mock_normalize.call_count, 2)

    def test_get_default_workflow_step_returns_none_when_all_steps_completed(self):
        workflow_state = {
            'step_statuses': {
                'rotation': 'completed',
                'keypoints': 'completed',
                'tracking': 'completed',
                'smoothing': 'completed',
                'dystonia': 'completed',
            }
        }

        with patch.object(
            workflow_service.ProjectService,
            '_normalize_workflow_status',
            side_effect=lambda status: status,
        ):
            result = workflow_service.get_default_workflow_step(workflow_state)

        self.assertIsNone(result)

    def test_execute_workflow_step_completes_successfully(self):
        generator = iter(
            [
                'Processing /srv/app/outputs/user_1/project-a/frame-1.png',
                'RESULT:[{"video":"sample.mp4"},{"video":"sample-2.mp4"}]',
            ]
        )
        current_job = SimpleNamespace(id='job-123', worker_name='worker-1')

        with patch.object(
            workflow_service.ProjectService,
            'get_projects_dir',
            return_value='/srv/app/outputs',
        ), patch.object(
            workflow_service.ProjectService,
            'mark_workflow_run_started',
        ) as mock_mark_started, patch.object(
            workflow_service.ProjectService,
            'append_log',
        ) as mock_append_log, patch.object(
            workflow_service.ProjectService,
            'update_last_step',
        ) as mock_update_last_step, patch.object(
            workflow_service.ProjectService,
            'finish_workflow_run',
        ) as mock_finish_run, patch.object(
            workflow_service.monitoring,
            'capture_exception_with_context',
        ) as mock_capture_exception, patch(
            'app.services.workflow_service.get_current_job',
            return_value=current_job,
        ), patch(
            'app.services.workflow_service.get_step_generator',
            return_value=generator,
        ):
            result = workflow_service.execute_workflow_step('user_1', 'project-a', 'rotation')

        self.assertEqual(
            result,
            {
                'status': 'completed',
                'step': 'rotation',
                'result_count': 2,
            },
        )
        mock_mark_started.assert_called_once_with(
            'user_1',
            'project-a',
            'rotation',
            job_id='job-123',
            worker_name='worker-1',
        )
        mock_append_log.assert_called_once_with(
            'user_1',
            'project-a',
            'Processing .../outputs/user/user_1/project-a/frame-1.png',
        )
        mock_update_last_step.assert_called_once_with('user_1', 'project-a', 'rotation')
        mock_finish_run.assert_called_once_with(
            'user_1',
            'project-a',
            'rotation',
            'completed',
            errors=[],
            error_details=[],
            job_id='job-123',
        )
        mock_capture_exception.assert_not_called()

    def test_execute_workflow_step_raises_when_generator_initialization_fails(self):
        current_job = SimpleNamespace(id='job-456', worker_name='worker-2')
        initialization_error = RuntimeError('missing input file')

        with patch.object(
            workflow_service.ProjectService,
            'get_projects_dir',
            return_value='/srv/app/outputs',
        ), patch.object(
            workflow_service.ProjectService,
            'mark_workflow_run_started',
        ) as mock_mark_started, patch.object(
            workflow_service.ProjectService,
            'append_log',
        ) as mock_append_log, patch.object(
            workflow_service.ProjectService,
            'finish_workflow_run',
        ) as mock_finish_run, patch.object(
            workflow_service.monitoring,
            'capture_exception_with_context',
        ) as mock_capture_exception, patch(
            'app.services.workflow_service.get_current_job',
            return_value=current_job,
        ), patch(
            'app.services.workflow_service.get_step_generator',
            side_effect=initialization_error,
        ):
            with self.assertRaises(RuntimeError):
                workflow_service.execute_workflow_step('user_1', 'project-a', 'rotation')

        mock_mark_started.assert_called_once_with(
            'user_1',
            'project-a',
            'rotation',
            job_id='job-456',
            worker_name='worker-2',
        )
        mock_append_log.assert_called_once_with(
            'user_1',
            'project-a',
            'ERROR: Failed to initialize rotation: missing input file',
        )
        mock_capture_exception.assert_called_once()
        _, capture_kwargs = mock_capture_exception.call_args
        self.assertEqual(capture_kwargs['contexts']['workflow']['phase'], 'generator_initialization')
        mock_finish_run.assert_called_once_with(
            'user_1',
            'project-a',
            'rotation',
            'failed',
            errors=['ERROR: Failed to initialize rotation: missing input file'],
            error_details=[
                {
                    'message': 'ERROR: Failed to initialize rotation: missing input file',
                    'category': 'user_fixable',
                    'next_action': 'Review project inputs or rerun the required earlier step.',
                }
            ],
            job_id='job-456',
        )

    def test_execute_workflow_step_handles_runtime_exception_during_generator_iteration(self):
        class ExplodingGenerator:
            def __iter__(self):
                yield 'Starting tracking'
                raise RuntimeError('worker crashed')

        current_job = SimpleNamespace(id='job-789', worker_name='worker-3')

        with patch.object(
            workflow_service.ProjectService,
            'get_projects_dir',
            return_value='/srv/app/outputs',
        ), patch.object(
            workflow_service.ProjectService,
            'mark_workflow_run_started',
        ), patch.object(
            workflow_service.ProjectService,
            'append_log',
        ) as mock_append_log, patch.object(
            workflow_service.ProjectService,
            'update_last_step',
        ) as mock_update_last_step, patch.object(
            workflow_service.ProjectService,
            'finish_workflow_run',
        ) as mock_finish_run, patch.object(
            workflow_service.monitoring,
            'capture_exception_with_context',
        ) as mock_capture_exception, patch(
            'app.services.workflow_service.get_current_job',
            return_value=current_job,
        ), patch(
            'app.services.workflow_service.get_step_generator',
            return_value=ExplodingGenerator(),
        ):
            result = workflow_service.execute_workflow_step('user_1', 'project-a', 'tracking')

        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['step'], 'tracking')
        self.assertEqual(
            result['errors'],
            ['ERROR: Unhandled tracking failure: worker crashed'],
        )
        self.assertEqual(
            result['error_details'],
            [
                {
                    'message': 'ERROR: Unhandled tracking failure: worker crashed',
                    'category': 'hard_failure',
                    'next_action': 'Inspect the traceback or service logs before retrying.',
                }
            ],
        )
        self.assertEqual(
            mock_append_log.call_args_list,
            [
                call('user_1', 'project-a', 'Starting tracking'),
                call('user_1', 'project-a', 'ERROR: Unhandled tracking failure: worker crashed'),
            ],
        )
        mock_capture_exception.assert_called_once()
        _, capture_kwargs = mock_capture_exception.call_args
        self.assertEqual(capture_kwargs['contexts']['workflow']['phase'], 'generator_execution')
        mock_update_last_step.assert_not_called()
        mock_finish_run.assert_called_once_with(
            'user_1',
            'project-a',
            'tracking',
            'failed',
            errors=['ERROR: Unhandled tracking failure: worker crashed'],
            error_details=[
                {
                    'message': 'ERROR: Unhandled tracking failure: worker crashed',
                    'category': 'hard_failure',
                    'next_action': 'Inspect the traceback or service logs before retrying.',
                }
            ],
            job_id='job-789',
        )

    def test_execute_workflow_step_marks_failed_when_generator_emits_error_message(self):
        generator = iter(
            [
                'Working on project inputs',
                'ERROR: Missing keypoints file for sample.mp4',
            ]
        )

        with patch.object(
            workflow_service.ProjectService,
            'get_projects_dir',
            return_value='/srv/app/outputs',
        ), patch.object(
            workflow_service.ProjectService,
            'mark_workflow_run_started',
        ), patch.object(
            workflow_service.ProjectService,
            'append_log',
        ) as mock_append_log, patch.object(
            workflow_service.ProjectService,
            'update_last_step',
        ) as mock_update_last_step, patch.object(
            workflow_service.ProjectService,
            'finish_workflow_run',
        ) as mock_finish_run, patch.object(
            workflow_service.monitoring,
            'capture_exception_with_context',
        ) as mock_capture_exception, patch(
            'app.services.workflow_service.get_current_job',
            return_value=SimpleNamespace(id='job-999', worker_name='worker-4'),
        ), patch(
            'app.services.workflow_service.get_step_generator',
            return_value=generator,
        ):
            result = workflow_service.execute_workflow_step('user_1', 'project-a', 'keypoints')

        self.assertEqual(result['status'], 'failed')
        self.assertEqual(
            result['errors'],
            ['ERROR: Missing keypoints file for sample.mp4'],
        )
        self.assertEqual(
            result['error_details'],
            [
                {
                    'message': 'ERROR: Missing keypoints file for sample.mp4',
                    'category': 'user_fixable',
                    'next_action': 'Review project inputs or rerun the required earlier step.',
                }
            ],
        )
        self.assertEqual(mock_append_log.call_count, 2)
        mock_update_last_step.assert_not_called()
        mock_capture_exception.assert_not_called()
        mock_finish_run.assert_called_once_with(
            'user_1',
            'project-a',
            'keypoints',
            'failed',
            errors=['ERROR: Missing keypoints file for sample.mp4'],
            error_details=[
                {
                    'message': 'ERROR: Missing keypoints file for sample.mp4',
                    'category': 'user_fixable',
                    'next_action': 'Review project inputs or rerun the required earlier step.',
                }
            ],
            job_id='job-999',
        )

    def test_sanitize_workflow_message_handles_empty_outputs_dir(self):
        with patch('app.services.workflow_service.os.getcwd', return_value='/srv/app'):
            result = workflow_service.sanitize_workflow_message('hello', outputs_dir=None)
        self.assertEqual(result, 'hello')

    def test_workflow_error_detection_ignores_warnings_and_filenames(self):
        self.assertFalse(workflow_service._is_workflow_error_message('    WARNING: ffmpeg unavailable for this clip, falling back to OpenCV...'))
        self.assertFalse(workflow_service._is_workflow_error_message('Processing trial_error_01.mp4...'))
        self.assertFalse(workflow_service._is_workflow_error_message('RESULT:{"error": "none"}'))
        self.assertTrue(workflow_service._is_workflow_error_message('ERROR: Missing input file'))
        self.assertTrue(workflow_service._is_workflow_error_message('  - Failed clip.mp4 with code 1'))

    def test_dystonia_service_errors_when_model_files_missing(self):
        import tempfile
        from app.services.dystonia_service import DystoniaService

        with tempfile.TemporaryDirectory() as tmpdir:
            fake_app = type('FakeApp', (), {'config': {'HOC_MODEL_DIR': tmpdir, 'OUTPUT_FOLDER': tmpdir}})()
            with patch('app.services.dystonia_service.current_app', fake_app), \
                 patch('app.services.project_service.ProjectService.get_project_path', return_value=tmpdir):
                messages = list(DystoniaService.analyze_project('user_1', 'demo'))

        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0].startswith('ERROR: Missing required HOC model files'))


if __name__ == '__main__':
    unittest.main()
