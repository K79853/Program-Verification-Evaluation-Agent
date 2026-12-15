import hashlib
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from verification import catalog, official


class MirrorTests(unittest.TestCase):
    def test_pinned_listing_can_change_order_but_not_contents(self):
        branches = ['bc', 'ab']
        names = {f'test/tests/{b}.tar.gz': b for b in branches}
        entry = {'branches': branches}
        files = [{'path': name, 'size': 4, 'type': 'file', 'lfs': {'oid': b * 32}}
                 for name, b in reversed(list(names.items()))]
        record = {'source': catalog.LOCK, 'task': entry,
                  'archives': {b: {'size': 4, 'sha256': b * 32} for b in branches}}
        pin = hashlib.sha256((json.dumps(record, indent=2) + '\n').encode()).hexdigest()
        with patch.object(catalog, 'metadata_pin', return_value=pin):
            with patch.object(catalog, 'urlopen', side_effect=[TimeoutError(), BytesIO(json.dumps(files).encode())]):
                self.assertEqual(catalog.pinned_metadata('test', entry, names), record)
            files[0]['size'] = 12
            with patch.object(catalog, 'urlopen', side_effect=lambda *a, **k: BytesIO(json.dumps(files).encode())):
                with self.assertRaisesRegex(ValueError, 'verify pinned'):
                    catalog.pinned_metadata('test', entry, names)

    def test_bad_mirror_does_not_publish(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'test.tar.gz'
            expected = {'size': 4, 'sha256': hashlib.sha256(b'good').hexdigest()}
            with patch.object(catalog, 'urlopen', side_effect=[TimeoutError(), BytesIO(b'evil')]):
                with self.assertRaisesRegex(ValueError, 'verify test archive'):
                    catalog.fetch_archive('test', path, expected, (catalog.HUB, catalog.MIRROR))
            self.assertFalse(path.exists())
            with patch.object(catalog, 'urlopen', side_effect=[TimeoutError(), BytesIO(b'good')]):
                source = catalog.fetch_archive('test', path, expected, (catalog.HUB, catalog.MIRROR))
            self.assertEqual(source, catalog.MIRROR)
            self.assertEqual(path.read_bytes(), b'good')

    def test_index_fallback(self):
        egress = Mock()
        egress.args.return_value = ['--network', 'isolated']
        official_url, tuna, cloud = official.PACKAGE_INDEXES
        timings = {official_url: 3.2, tuna: None, cloud: 0.23, 'https://unlisted.invalid': 0.1}
        with patch.object(official, 'docker', return_value=json.dumps(timings)) as run:
            self.assertEqual(official.select_index(egress, 'sha256:123', 'job')[0], cloud)
            args = run.call_args.args
            for option in ('--rm', 'isolated', 'verification.owner=job', '--read-only', 'sha256:123'):
                self.assertIn(option, args)
            self.assertTrue(any(a.startswith('pytest-timeout==') and '--hash=sha256:' in a for a in args))
            self.assertIn('--require-hashes', official.INDEX_CHECK)
            compile(official.INDEX_CHECK, 'probe', 'exec')
        with patch.object(official, 'docker', return_value='{}'):
            with self.assertRaisesRegex(ValueError, 'locked wheel'):
                official.select_index(egress, 'image', None)

    def test_job_dns_uses_first_valid_response_then_reuses_provider(self):
        from threading import Event
        from verification import job_gateway as gateway
        stalled = Event()
        started = Event()
        def request(endpoint):
            if endpoint == 'slow':
                started.set()
                stalled.wait(2)
                raise TimeoutError()
            self.assertTrue(started.wait(1))
            return BytesIO(b'answer')
        endpoints = ('slow', 'ready')
        with patch.object(gateway, 'opener', create=True) as opener, patch.dict(gateway.working, clear=True):
            opener.open.side_effect = lambda url, timeout: request(url)
            try:
                self.assertEqual(gateway.doh_request(endpoints, str, lambda r: r.read()), b'answer')
                self.assertEqual(gateway.working[endpoints], 'ready')
            finally:
                stalled.set()
            opener.reset_mock()
            self.assertEqual(gateway.doh_request(endpoints, str, lambda r: r.read()), b'answer')
            opener.open.assert_called_once_with('ready', timeout=3)

    def test_job_dns_pinned_endpoint_does_not_leak_queries_on_failure(self):
        from verification import job_gateway as gateway
        endpoints = ('configured',)
        with patch.object(gateway, 'opener', create=True) as opener, patch.dict(gateway.working, clear=True):
            gateway.working[endpoints] = 'configured'
            opener.open.side_effect = TimeoutError()
            with self.assertRaises(OSError):
                gateway.doh_request(endpoints, str, lambda r: r.read())
            opener.open.assert_called_once_with('configured', timeout=3)
