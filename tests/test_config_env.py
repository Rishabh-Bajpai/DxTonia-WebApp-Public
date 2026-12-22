import importlib
import os
import unittest
from unittest.mock import patch

import config as config_module


class ConfigEnvTests(unittest.TestCase):
    def test_prefixed_path_env_overrides_default_runtime_roots(self):
        overrides = {
            'DXTONIA_BASE_DIR': '/tmp/dxtonia-staging-app',
            'DXTONIA_UPLOAD_FOLDER': '/tmp/dxtonia-staging-uploads',
            'DXTONIA_OUTPUT_FOLDER': '/tmp/dxtonia-staging-outputs',
            'DXTONIA_INSTANCE_FOLDER': '/tmp/dxtonia-staging-instance',
            'DXTONIA_DATABASE_PATH': '/tmp/dxtonia-staging-instance/custom.sqlite3',
        }
        try:
            with patch.dict(os.environ, overrides, clear=False):
                reloaded = importlib.reload(config_module)
                self.assertEqual(reloaded.Config.BASE_DIR, '/tmp/dxtonia-staging-app')
                self.assertEqual(reloaded.Config.UPLOAD_FOLDER, '/tmp/dxtonia-staging-uploads')
                self.assertEqual(reloaded.Config.OUTPUT_FOLDER, '/tmp/dxtonia-staging-outputs')
                self.assertEqual(reloaded.Config.INSTANCE_FOLDER, '/tmp/dxtonia-staging-instance')
                self.assertEqual(reloaded.Config.DATABASE_PATH, '/tmp/dxtonia-staging-instance/custom.sqlite3')
                self.assertEqual(
                    reloaded.Config.SQLALCHEMY_DATABASE_URI,
                    'sqlite:////tmp/dxtonia-staging-instance/custom.sqlite3',
                )
        finally:
            # Reload only after the patched environment is restored so the
            # module does not keep the temporary staging paths.
            importlib.reload(config_module)

    def test_legacy_unprefixed_paths_remain_supported(self):
        overrides = {
            'BASE_DIR': '/tmp/dxtonia-legacy-app',
            'UPLOAD_FOLDER': '/tmp/dxtonia-legacy-uploads',
            'INSTANCE_FOLDER': '/tmp/dxtonia-legacy-instance',
            'DATABASE_PATH': '/tmp/dxtonia-legacy-instance/legacy.sqlite3',
        }
        try:
            with patch.dict(os.environ, overrides, clear=False):
                reloaded = importlib.reload(config_module)
                self.assertEqual(reloaded.Config.BASE_DIR, '/tmp/dxtonia-legacy-app')
                self.assertEqual(reloaded.Config.UPLOAD_FOLDER, '/tmp/dxtonia-legacy-uploads')
                self.assertEqual(reloaded.Config.INSTANCE_FOLDER, '/tmp/dxtonia-legacy-instance')
                self.assertEqual(reloaded.Config.DATABASE_PATH, '/tmp/dxtonia-legacy-instance/legacy.sqlite3')
        finally:
            # Reload only after the patched environment is restored so the
            # module does not keep the temporary legacy paths.
            importlib.reload(config_module)

    def test_hoc_model_dir_honors_models_folder_override(self):
        overrides = {
            'DXTONIA_MODELS_FOLDER': '/tmp/dxtonia-shared-models',
            'DXTONIA_HOC_MODEL_DIR': '',
        }
        try:
            with patch.dict(os.environ, overrides, clear=False):
                reloaded = importlib.reload(config_module)
                self.assertEqual(reloaded.Config.MODELS_FOLDER, '/tmp/dxtonia-shared-models')
                self.assertEqual(
                    reloaded.Config.HOC_MODEL_DIR,
                    '/tmp/dxtonia-shared-models/HOCmodel',
                )
        finally:
            importlib.reload(config_module)

    def test_explicit_hoc_model_dir_override_still_wins(self):
        overrides = {
            'DXTONIA_MODELS_FOLDER': '/tmp/dxtonia-shared-models',
            'DXTONIA_HOC_MODEL_DIR': '/tmp/dxtonia-custom-hoc',
        }
        try:
            with patch.dict(os.environ, overrides, clear=False):
                reloaded = importlib.reload(config_module)
                self.assertEqual(reloaded.Config.HOC_MODEL_DIR, '/tmp/dxtonia-custom-hoc')
        finally:
            importlib.reload(config_module)

    def test_severity_model_path_honors_models_folder_and_override(self):
        default_overrides = {
            'DXTONIA_MODELS_FOLDER': '/tmp/dxtonia-shared-models',
            'DXTONIA_SEVERITY_MODEL_PATH': '',
            'DXTONIA_SEVERITY_PREDICTOR': '',
        }
        try:
            with patch.dict(os.environ, default_overrides, clear=False):
                reloaded = importlib.reload(config_module)
                self.assertEqual(
                    reloaded.Config.SEVERITY_MODEL_PATH,
                    '/tmp/dxtonia-shared-models/severity/model.pt',
                )
                self.assertEqual(reloaded.Config.SEVERITY_PREDICTOR, '')
        finally:
            importlib.reload(config_module)

        explicit_overrides = {
            'DXTONIA_MODELS_FOLDER': '/tmp/dxtonia-shared-models',
            'DXTONIA_SEVERITY_MODEL_PATH': '/tmp/dxtonia-custom-severity.pt',
            'DXTONIA_SEVERITY_PREDICTOR': 'custom_pkg.predictor:CustomPredictor',
        }
        try:
            with patch.dict(os.environ, explicit_overrides, clear=False):
                reloaded = importlib.reload(config_module)
                self.assertEqual(
                    reloaded.Config.SEVERITY_MODEL_PATH,
                    '/tmp/dxtonia-custom-severity.pt',
                )
                self.assertEqual(
                    reloaded.Config.SEVERITY_PREDICTOR,
                    'custom_pkg.predictor:CustomPredictor',
                )
        finally:
            importlib.reload(config_module)

    def test_backup_root_defaults_under_base_dir_and_honors_override(self):
        default_overrides = {
            'DXTONIA_BASE_DIR': '/tmp/dxtonia-portable-app',
            'DXTONIA_BACKUP_ROOT': '',
        }
        try:
            with patch.dict(os.environ, default_overrides, clear=False):
                reloaded = importlib.reload(config_module)
                self.assertEqual(reloaded.Config.BACKUP_ROOT, '/tmp/dxtonia-portable-app/backups')
        finally:
            importlib.reload(config_module)

        override = {'DXTONIA_BACKUP_ROOT': '/tmp/dxtonia-custom-backups'}
        try:
            with patch.dict(os.environ, override, clear=False):
                reloaded = importlib.reload(config_module)
                self.assertEqual(reloaded.Config.BACKUP_ROOT, '/tmp/dxtonia-custom-backups')
        finally:
            importlib.reload(config_module)


if __name__ == '__main__':
    unittest.main()
