import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from verification import executor, guest_streams, portable


class GuestStreamTests(unittest.TestCase):
    def run_guest(self, script, payload=b'', merged=False):
        def check_pipe(fd, user, group):
            self.assertTrue(stat.S_ISFIFO(os.fstat(fd).st_mode))
            self.assertEqual((user, group), (1000, 1000))

        with patch.object(guest_streams.os, 'fchown', side_effect=check_pipe) as owner:
            p = guest_streams.run_command([sys.executable, '-I', '-c', script], uid=1000,
                                          payload=payload, merged=merged, cwd='/', env={})
            self.assertEqual(owner.call_count, 2 if merged else 3)
            return p

    def test_stream_links_follow_the_opening_process(self):
        with TemporaryDirectory() as tmp:
            dev = Path(tmp)
            guest_streams.install_links(dev)
            self.assertEqual(os.readlink(dev / 'fd'), '/proc/self/fd')
            for fd, name in enumerate(('stdin', 'stdout', 'stderr')):
                self.assertEqual(os.readlink(dev / name), f'/proc/self/fd/{fd}')
            script = f"""
from pathlib import Path
dev = Path({tmp!r})
with (dev / 'stderr').open('w') as errors:
    print('diagnostic', file=errors)
print((dev / 'stdin').read_bytes().decode())
"""
            p = self.run_guest(script, b'input')
            self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b'input\n', b'diagnostic\n'))

    def test_drain_both_streams_while_sending_large_input(self):
        payload = b'x' * 262144
        p = self.run_guest("""
import sys
sys.stderr.buffer.write(b'y' * 262144)
sys.stdout.buffer.write(sys.stdin.buffer.read())
""", payload)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, payload, b'y' * len(payload)))

    def test_merged_output_and_early_input_close(self):
        script = "import os, sys; os.close(0); os.write(1,b'a'); os.write(2,b'b'); sys.exit(7)"
        p = self.run_guest(script, b'x' * 262144, merged=True)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (7, b'ab', None))


class PortableTests(unittest.TestCase):
    def test_guest_limits_explicit_and_auto_xdist_workers_only_during_tests(self):
        from unittest.mock import Mock
        from verification import portable_sdk
        for snapshot, workers, serial, expected in [(None, 1, False, None), ('frozen', 1, False, 1),
                                                     ('frozen', 3, True, 1), ('frozen', 2, False, 2)]:
            job = Mock(snapshot=snapshot, pytest_workers=workers, env={})
            with patch.object(portable_sdk, 'Guest') as guest:
                portable_sdk.Environment(job, serial)
                env = guest.call_args.kwargs['env']
                if expected is None:
                    self.assertNotIn('--maxprocesses', env['PYTEST_ADDOPTS'])
                else:
                    self.assertEqual(env['PYTEST_XDIST_AUTO_NUM_WORKERS'], str(expected))
                    self.assertIn(f'--maxprocesses={expected}', env['PYTEST_ADDOPTS'].split())

    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_snapshot_has_readonly_backing_and_disposable_changes(self):
        with TemporaryDirectory() as tmp, patch.object(portable.os, 'chown') as owner:
            disk = Path(tmp) / 'source'
            disk.write_bytes(b'clean')
            self.assertEqual(portable.attach_disk(Path(tmp), disk, True), '/tmp/delta,/image/base')
            backing = Path(tmp) / 'image/base'
            owner.assert_called_once_with(backing, 0, 65534)
            self.assertTrue(backing.samefile(disk))
            self.assertEqual(backing.stat().st_mode & 0o777, 0o440)

    def test_engine_preferred(self):
        with patch.object(executor, 'check_engine', return_value='29.1.0'):
            self.assertEqual('docker', executor.backend())

    def test_memory_profile_is_private_to_each_guest(self):
        with TemporaryDirectory() as tmp, patch.object(portable.os, 'fchown') as owner:
            root = Path(tmp)
            (root / 'tmp').mkdir()
            limit = root / 'limit'
            limit.write_text('1048576\n')
            self.assertEqual(portable.guest_memory(root, limit), ['mem=1024M'])
            self.assertFalse((root / 'tmp/swap').exists())
            limit.write_text('65530\n')
            self.assertEqual(portable.guest_memory(root, limit), ['mem=264M', 'ubd3=/tmp/swap'])
            owner.assert_called_once()
            swap = root / 'tmp/swap'
            self.assertEqual(swap.stat().st_mode & 0o777, 0o600)
            self.assertEqual(swap.stat().st_size, 896 << 20)
            self.assertEqual(limit.read_text(), '65530\n')
            with self.assertRaises(FileExistsError):
                portable.guest_memory(root, limit)
        self.assertFalse(swap.exists())

    def test_only_unconfigured_pod_automatically_uses_guest(self):
        with (patch.object(executor, 'check_engine', side_effect=executor.EngineUnavailable()),
              patch.object(Path, 'exists', return_value=False),
              patch.object(os, 'geteuid', return_value=0)):
            with self.assertRaises(executor.EngineUnavailable):
                executor.backend()
            os.environ['KUBERNETES_SERVICE_HOST'] = 'cluster'
            self.assertEqual('uml', executor.backend())
            os.environ['DOCKER_HOST'] = 'unix:///explicit'
            with self.assertRaises(executor.EngineUnavailable):
                executor.backend()

    def test_no_private_egress(self):
        with patch.object(portable.gateway, 'upstream', None, create=True):
            for name in ('localhost', 'service.ns.svc.cluster.local', 'metadata.internal', 'bad.invalid'):
                with self.assertRaises(PermissionError):
                    portable.public(name)
            for ip in ('127.0.0.1', '10.23.0.1', '169.254.169.254', '198.18.0.1'):
                with patch.object(portable.socket, 'gethostbyname', return_value=ip):
                    with self.assertRaises(PermissionError):
                        portable.public('test.example.org')

    def test_guest_env_is_not_inherited(self):
        with patch.dict(os.environ, {'DEVSTAR_TOKEN': 'test', 'DEEPSEEK_API_KEY': 'test'}):
            guest = portable.Guest('/unused', online=False)
            self.assertFalse({'DEVSTAR_TOKEN', 'DEEPSEEK_API_KEY', 'HTTP_PROXY'} & guest.env.keys())
            self.assertEqual(guest.ports, {})
