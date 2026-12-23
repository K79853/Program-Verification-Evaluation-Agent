import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from verification import executor, scope


class ScopeTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_register_via_instance_token_without_a_hint(self):
        request = scope.requested_scope()
        self.assertEqual(request, {'kind': 'repository'})
        result = {'scope': {'kind': 'repository', 'repo_id': 83},
                  'service_account': {'token': 'not-for-export'}}
        self.assertEqual(scope.bind(request, result), 83)
        self.assertEqual(os.environ['DEVSTAR_AGENT_SCOPE_REPO_ID'], '83')
        self.assertNotIn('not-for-export', os.environ.values())
        self.assertEqual(scope.check_repositories({'repository': {'id': 83}}, {}), 83)

    def test_cannot_learn_scope_from_an_event(self):
        for response in (None, {}, {'scope': None}, {'scope': {'kind': 'owner', 'repo_id': 8}},
                         {'scope': {'kind': 'repository', 'repo_id': True}}):
            with self.assertRaises(ValueError):
                scope.bind(scope.requested_scope(), response)
            self.assertNotIn('DEVSTAR_AGENT_SCOPE_REPO_ID', os.environ)

    def test_explicit_bindings_must_match(self):
        os.environ['WORK_REPO_ID'] = '83'
        self.assertEqual(scope.bind(scope.requested_scope(), None), 83)
        with self.assertRaises(ValueError):
            scope.bind(scope.requested_scope(), {'scope': {'kind': 'repository', 'repo_id': 9}})
        for malformed in ('0', '-1', ' 83', '../83', '3.0', '22'):
            os.environ['DEVSTAR_AGENT_SCOPE_REPO_ID'] = malformed
            with self.assertRaises(ValueError):
                scope.requested_scope()
        os.environ['DEVSTAR_AGENT_SCOPE_REPO_ID'] = '83'
        os.environ['DEVSTAR_AGENT_SCOPE_KIND'] = 'owner'
        with self.assertRaises(ValueError):
            scope.requested_scope()

    def test_reject_mixed_repository_events(self):
        os.environ['DEVSTAR_AGENT_SCOPE_REPO_ID'] = '83'
        repo = {'id': 83, 'full_name': 'example/project'}
        for conflict in ({'id': 91}, {'id': True}, {'full_name': 'other/project'}):
            for source in ('repository', 'task', 'runtime_task'):
                body = {source: conflict if source == 'repository' else
                        {'phase': 'native', 'repository': conflict}}
                with self.assertRaises(ValueError):
                    scope.check_repositories({'repository': repo}, body)
        with self.assertRaises(ValueError):
            scope.check_repositories({}, {})

    def test_platform_socket_without_overriding_explicit_host(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as sock:
            path = Path(tmp) / 'docker.sock'
            sock.bind(str(path))
            def paths(value):
                return path if value == '/run/devstar/docker/docker.sock' else Path(tmp) / 'absent'
            with (patch.object(executor, 'Path', side_effect=paths) as cls):
                cls.home.return_value = Path(tmp)
                executor.select_endpoint()
                self.assertEqual(os.environ['DOCKER_HOST'], 'unix://' + str(path))
                os.environ['DOCKER_HOST'] = 'unix:///managed/docker.sock'
                executor.select_endpoint()
                self.assertEqual(os.environ['DOCKER_HOST'], 'unix:///managed/docker.sock')
