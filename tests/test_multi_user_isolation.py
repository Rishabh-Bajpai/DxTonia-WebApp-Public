import tempfile
import unittest
from pathlib import Path

from app import create_app
from app.services.auth_service import AuthService
from tests.test_smoke import build_test_config


class MultiUserIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmpdir.name)
        self.app = create_app(build_test_config(self.base_dir))
        self.alice_client = self.app.test_client()
        self.bob_client = self.app.test_client()

    def tearDown(self):
        self.tmpdir.cleanup()

    def _register_and_create_project(self, client, email, project_name):
        register_response = client.post(
            '/register',
            data={
                'email': email,
                'password': 'Password1',
                'confirm_password': 'Password1',
            },
            follow_redirects=False,
        )
        self.assertEqual(register_response.status_code, 302)

        create_response = client.post(
            '/create_project',
            data={'name': project_name, 'description': f'{project_name} description'},
            follow_redirects=False,
        )
        self.assertEqual(create_response.status_code, 302)

    def test_users_only_see_their_own_projects_and_directories(self):
        self._register_and_create_project(self.alice_client, 'alice@example.com', 'alice-project')
        self._register_and_create_project(self.bob_client, 'bob@example.com', 'bob-project')

        with self.app.app_context():
            alice = AuthService.get_user_by_email('alice@example.com')
            bob = AuthService.get_user_by_email('bob@example.com')

        self.assertIsNotNone(alice)
        self.assertIsNotNone(bob)
        if not alice or not bob:
            self.fail('Expected both test users to exist')

        self.assertTrue((self.base_dir / 'outputs' / alice['storage_key'] / 'alice-project').is_dir())
        self.assertTrue((self.base_dir / 'outputs' / bob['storage_key'] / 'bob-project').is_dir())

        alice_index = self.alice_client.get('/')
        bob_index = self.bob_client.get('/')

        self.assertEqual(alice_index.status_code, 200)
        self.assertEqual(bob_index.status_code, 200)
        self.assertIn(b'alice-project', alice_index.data)
        self.assertNotIn(b'bob-project', alice_index.data)
        self.assertIn(b'bob-project', bob_index.data)
        self.assertNotIn(b'alice-project', bob_index.data)

        alice_open_bob = self.alice_client.get('/project/bob-project', follow_redirects=True)
        bob_open_alice = self.bob_client.get('/project/alice-project', follow_redirects=True)

        self.assertEqual(alice_open_bob.status_code, 200)
        self.assertEqual(bob_open_alice.status_code, 200)
        self.assertNotIn(b'bob-project', alice_open_bob.data)
        self.assertNotIn(b'alice-project', bob_open_alice.data)


if __name__ == '__main__':
    unittest.main()
