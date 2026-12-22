import unittest
from unittest.mock import MagicMock, patch

import app.jobs as jobs


class JobsTests(unittest.TestCase):
    @patch('app.jobs.execute_workflow_step')
    @patch('app.jobs.create_app')
    def test_run_workflow_step_job_creates_app_context_and_delegates(self, mock_create_app, mock_execute):
        state = {'context_active': False}
        context_manager = MagicMock()

        def enter_context():
            state['context_active'] = True

        def exit_context(exc_type, exc, tb):
            state['context_active'] = False

        context_manager.__enter__.side_effect = enter_context
        context_manager.__exit__.side_effect = exit_context

        app = MagicMock()
        app.app_context.return_value = context_manager
        mock_create_app.return_value = app

        def execute_side_effect(*args, **kwargs):
            self.assertTrue(state['context_active'])
            return 'workflow-result'

        mock_execute.side_effect = execute_side_effect

        result = jobs.run_workflow_step_job('alice', 'project-x', 'track', job_id='job-123')

        self.assertEqual(result, 'workflow-result')
        mock_create_app.assert_called_once_with(jobs.Config)
        app.app_context.assert_called_once_with()
        mock_execute.assert_called_once_with('alice', 'project-x', 'track', job_id='job-123')
        self.assertFalse(state['context_active'])


if __name__ == '__main__':
    unittest.main()
