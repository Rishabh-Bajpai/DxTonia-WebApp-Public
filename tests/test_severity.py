import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from app import create_app
from app.extensions import db
from app.routes import normalize_result_records
from app.services.auth_service import AuthService
from app.services.dystonia_service import DystoniaService
from app.services.project_service import ProjectService
from app.services.workflow_service import _is_workflow_error_message
from tests.test_smoke import build_test_config


class _StubSeverityPredictor:
    instances = []
    calls = 0

    def __init__(self, model_path=None):
        self.model_path = model_path
        _StubSeverityPredictor.instances.append(self)

    def predict_from_xy(self, x_video, y_video):
        _StubSeverityPredictor.calls += 1
        return 4.256


def _make_sample_xy(n_frames=5):
    rng = np.random.default_rng(7)
    x = rng.uniform(80.0, 220.0, size=(n_frames, 25))
    y = rng.uniform(100.0, 400.0, size=(n_frames, 25))
    x[:, 10] = 100.0
    y[:, 10] = 200.0
    x[:, 11] = 102.0
    y[:, 11] = 300.0
    x[:, 13] = 140.0
    y[:, 13] = 205.0
    x[:, 14] = 142.0
    y[:, 14] = 305.0
    return x, y


class SeverityPluginTestCase(unittest.TestCase):
    def setUp(self):
        _StubSeverityPredictor.instances.clear()
        _StubSeverityPredictor.calls = 0
        DystoniaService._severity_predictor_cache.clear()

    def test_dystonia_service_gating_and_pluggable_predictor(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            models_dir = Path(tmpdir) / 'HOCmodel'
            models_dir.mkdir(parents=True)
            for name in DystoniaService.MODEL_FILES:
                (models_dir / name).write_bytes(b'stub')

            project_dir = Path(tmpdir) / 'project'
            frame_dir = project_dir / 'data' / 'raw_json' / 'clip1'
            frame_dir.mkdir(parents=True)
            x, y = _make_sample_xy(n_frames=5)
            for frame_idx in range(5):
                keypoints = []
                for kp in range(25):
                    keypoints.extend([float(x[frame_idx, kp]), float(y[frame_idx, kp]), 0.9])
                (frame_dir / f'frame_{frame_idx:03d}.json').write_text(
                    json.dumps({'people': [{'person_id': 0, 'pose_keypoints_2d': keypoints}]}),
                    encoding='utf-8',
                )

            fake_logger = type(
                'FakeLogger',
                (),
                {'debug': lambda *a, **k: None, 'info': lambda *a, **k: None, 'warning': lambda *a, **k: None},
            )()

            plugin_spec = f'{__name__}:_StubSeverityPredictor'
            plugin_app = type('FakeApp', (), {
                'config': {
                    'HOC_MODEL_DIR': str(models_dir),
                    'SEVERITY_MODEL_PATH': str(Path(tmpdir) / 'model.pt'),
                    'SEVERITY_PREDICTOR': plugin_spec,
                    'OUTPUT_FOLDER': tmpdir,
                },
                'logger': fake_logger,
            })()

            # Binary negative -> 0.0 and external predictor is NOT invoked
            with patch('app.services.dystonia_service.current_app', plugin_app), \
                 patch('app.services.project_service.ProjectService.get_project_path', return_value=str(project_dir)), \
                 patch('app.services.project_service.ProjectService.load_patient_selection', return_value=None), \
                 patch.object(DystoniaService, '_predict', return_value=0):
                messages = list(DystoniaService.analyze_project('user_1', 'demo'))

            self.assertEqual(_StubSeverityPredictor.calls, 0)
            self.assertFalse(any(_is_workflow_error_message(m) for m in messages))
            df = pd.read_csv(project_dir / 'dystonia_results.csv')
            self.assertEqual(df.loc[0, 'Dystonia Detected'], 'No')
            self.assertEqual(float(df.loc[0, 'GDRS Severity Score']), 0.0)

            # Binary positive with plugin configured -> dynamically loads, caches, rounds score
            with patch('app.services.dystonia_service.current_app', plugin_app), \
                 patch('app.services.project_service.ProjectService.get_project_path', return_value=str(project_dir)), \
                 patch('app.services.project_service.ProjectService.load_patient_selection', return_value=None), \
                 patch.object(DystoniaService, '_predict', return_value=1):
                messages = list(DystoniaService.analyze_project('user_1', 'demo'))

            self.assertEqual(_StubSeverityPredictor.calls, 1)
            self.assertEqual(len(_StubSeverityPredictor.instances), 1)
            self.assertFalse(any(_is_workflow_error_message(m) for m in messages))
            df = pd.read_csv(project_dir / 'dystonia_results.csv')
            self.assertEqual(df.loc[0, 'Dystonia Detected'], 'Yes')
            self.assertEqual(float(df.loc[0, 'GDRS Severity Score']), 4.26)

            # Second positive run reuses cached predictor instance
            with patch('app.services.dystonia_service.current_app', plugin_app), \
                 patch('app.services.project_service.ProjectService.get_project_path', return_value=str(project_dir)), \
                 patch('app.services.project_service.ProjectService.load_patient_selection', return_value=None), \
                 patch.object(DystoniaService, '_predict', return_value=1):
                list(DystoniaService.analyze_project('user_1', 'demo'))
            self.assertEqual(_StubSeverityPredictor.calls, 2)
            self.assertEqual(len(_StubSeverityPredictor.instances), 1)

            # Binary positive with no plugin configured -> Unavailable warning, not workflow error
            unconfigured_app = type('FakeApp', (), {
                'config': {
                    'HOC_MODEL_DIR': str(models_dir),
                    'SEVERITY_MODEL_PATH': str(Path(tmpdir) / 'missing.pt'),
                    'SEVERITY_PREDICTOR': '',
                    'OUTPUT_FOLDER': tmpdir,
                },
                'logger': fake_logger,
            })()
            with patch('app.services.dystonia_service.current_app', unconfigured_app), \
                 patch('app.services.project_service.ProjectService.get_project_path', return_value=str(project_dir)), \
                 patch('app.services.project_service.ProjectService.load_patient_selection', return_value=None), \
                 patch.object(DystoniaService, '_predict', return_value=1):
                messages = list(DystoniaService.analyze_project('user_1', 'demo'))

            self.assertFalse(any(_is_workflow_error_message(m) for m in messages))
            self.assertTrue(any('WARNING: No external severity predictor configured' in m for m in messages))
            df = pd.read_csv(project_dir / 'dystonia_results.csv')
            self.assertEqual(df.loc[0, 'Dystonia Detected'], 'Yes')
            self.assertEqual(str(df.loc[0, 'GDRS Severity Score']), 'Unavailable')

    def test_normalize_result_records_handles_legacy_and_severity_rows(self):
        records = [
            {'Video Name': 'legacy_pos', 'Dystonia Detected': 'Yes', 'Result Summary': 'Detected'},
            {'Video Name': 'legacy_neg', 'Dystonia Detected': 'No', 'Result Summary': 'Not detected'},
            {'Video Name': 'nan_pos', 'Dystonia Detected': 'Yes', 'GDRS Severity Score': float('nan')},
            {'Video Name': 'new_pos', 'Dystonia Detected': 'Yes', 'GDRS Severity Score': 5.3},
            {'Video Name': 'new_neg', 'Dystonia Detected': 'No', 'GDRS Severity Score': 0},
            {'Video Name': 'unavail', 'Dystonia Detected': 'Yes', 'GDRS Severity Score': 'Unavailable'},
        ]
        norm = {r['video']: r for r in normalize_result_records(records)}
        self.assertEqual(norm['legacy_pos']['severity_score'], 'N/A')
        self.assertEqual(norm['legacy_neg']['severity_score'], '0.0')
        self.assertEqual(norm['nan_pos']['severity_score'], 'N/A')
        self.assertEqual(norm['new_pos']['severity_score'], '5.30')
        self.assertEqual(norm['new_neg']['severity_score'], '0.0')
        self.assertEqual(norm['unavail']['severity_score'], 'Unavailable')

    def test_results_page_and_pdf_render_severity_column(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            app = create_app(build_test_config(base))
            with app.app_context():
                db.create_all()
                user = AuthService.create_user('sev@example.com', 'Password1')
                ProjectService.create_project(user['storage_key'], 'sev-proj', 'Severity UI test')
                proj_path = Path(ProjectService.get_project_path(user['storage_key'], 'sev-proj'))
                (proj_path / 'dystonia_results.csv').write_text(
                    'Project Name,Video Name,Selected Patient ID,Dystonia Detected,GDRS Severity Score,Result Summary,Analysis Timestamp\n'
                    'sev-proj,pos_vid,0,Yes,6.42,Detected patterns,2026-12-22T01:00:00\n'
                    'sev-proj,neg_vid,0,No,0.0,Not detected,2026-12-22T01:00:00\n',
                    encoding='utf-8',
                )

            client = app.test_client()
            client.post('/login', data={'email': 'sev@example.com', 'password': 'Password1'}, follow_redirects=True)

            resp = client.get('/project/sev-proj/results')
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertIn('Severity (GDRS)', html)
            self.assertIn('6.42', html)
            self.assertIn('0.0', html)

            pdf_resp = client.get('/project/sev-proj/download_results_pdf')
            self.assertEqual(pdf_resp.status_code, 200)
            self.assertEqual(pdf_resp.mimetype, 'application/pdf')
            self.assertTrue(pdf_resp.data.startswith(b'%PDF'))

            # Legacy CSV without severity column remains readable
            with app.app_context():
                (proj_path / 'dystonia_results.csv').write_text(
                    'Project Name,Video Name,Selected Patient ID,Dystonia Detected,Result Summary,Analysis Timestamp\n'
                    'sev-proj,old_pos,0,Yes,Detected patterns,2026-12-22T01:00:00\n'
                    'sev-proj,old_neg,0,No,Not detected,2026-12-22T01:00:00\n',
                    encoding='utf-8',
                )
            legacy_resp = client.get('/project/sev-proj/results')
            self.assertEqual(legacy_resp.status_code, 200)
            legacy_html = legacy_resp.get_data(as_text=True)
            self.assertIn('N/A', legacy_html)
            self.assertIn('0.0', legacy_html)


if __name__ == '__main__':
    unittest.main()
