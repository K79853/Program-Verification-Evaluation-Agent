import os
import subprocess
import unittest
from unittest.mock import Mock, patch

from verification import executor, network


class ExecutionTests(unittest.TestCase):
    def test_no_daemon_is_not_a_coding_failure(self):
        with (patch.dict(os.environ, {'KUBERNETES_SERVICE_HOST': 'cluster'}),
              patch.object(subprocess, 'run', side_effect=OSError('private endpoint'))):
            with self.assertRaisesRegex(ValueError, '未执行候选代码'):
                executor.check_engine()
            self.assertIn('Pod', executor.status())
            self.assertNotIn('private endpoint', executor.status())

    def test_use_engine_not_cli_version(self):
        with patch.object(subprocess, 'run', return_value=Mock(stdout='26.1.3\n')) as run:
            self.assertEqual('26.1.3', executor.check_engine())
            self.assertIn('{{.Server.Version}}', run.call_args.args[0])
        for version in ('25.0.0', 'unknown', ''):
            with (patch.object(subprocess, 'run', return_value=Mock(stdout=version)),
                  self.assertRaises(ValueError)):
                executor.check_engine()

    def test_bridge_is_internal_without_host_gateway(self):
        for version, flag in [('26.1.3', 'inhibit_ipv4=true'), ('27.5.1', 'inhibit_ipv4=true'),
                              ('29.3.1', 'gateway_mode_ipv4=isolated')]:
            with patch.dict(os.environ, {'VE_NETWORK_MTU': '1350'}):
                private = executor.bridge_options(version, internal=True)
                uplink = executor.bridge_options(version, internal=False)
                self.assertIn('--internal', private)
                self.assertIn('com.docker.network.bridge.' + flag, private)
                self.assertNotIn('--internal', uplink)
                for opts in (private, uplink):
                    self.assertIn('com.docker.network.driver.mtu=1350', opts)
        with patch.dict(os.environ, {'VE_NETWORK_MTU': 'bad'}), self.assertRaises(ValueError):
            executor.bridge_options('29.3.1', internal=True)

    def test_pod_name_never_selects_another_container(self):
        docker = Mock()
        with patch.object(network.socket, 'gethostname', return_value='agent-pod'):
            self.assertEqual('python:3.12-slim', network.sidecar_image(docker))
        docker.assert_not_called()

    def test_pull_errors_do_not_publish_credentials(self):
        message = executor.pull_error(b'https://private-token@example.com: TLS handshake timeout')
        self.assertNotIn('private-token', message)
        self.assertIn('MTU', message)
        self.assertIn('DNS', executor.pull_error(b'no such host'))
        self.assertIn('授权', executor.pull_error(b'unauthorized'))
