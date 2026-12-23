import hashlib
from io import BytesIO
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from verification import catalog, official, portable_sdk


class MirrorTests(unittest.TestCase):
    def test_guest_index_accepts_skipped_origin_and_only_selects_probed_sources(self):
        indexes = official.PACKAGE_INDEXES
        tuna, cloud, origin = indexes
        with TemporaryDirectory() as tmp, patch.object(portable_sdk, 'Guest') as guest:
            disk = Path(tmp)
            (disk / 'image.json').write_text(json.dumps(dict(ref='pin', config='image', env=[])))
            job = portable_sdk.LinuxJob(disk, 'pin', '')
            run = guest.return_value.__enter__.return_value.run
            for values, expected in [
                ({tuna: None, cloud: 0.7}, cloud),
                ({tuna: 0.2, cloud: 1.1}, tuna),
                ({tuna: None, cloud: None, origin: 0.5}, origin),
                ({tuna: None, cloud: None, 'https://unknown.invalid': 0.1}, None),
            ]:
                with self.subTest(probe=values):
                    run.return_value = CompletedProcess([], 0, stdout=json.dumps(values))
                    if expected is None:
                        with self.assertRaisesRegex(ValueError, '锁定的评测依赖'):
                            job.index(official.INDEX_CHECK, 'package', indexes)
                    else:
                        self.assertEqual(job.index(official.INDEX_CHECK, 'package', indexes), (expected, values))
                        self.assertEqual(job.env['PIP_INDEX_URL'], expected)

    def test_origin_redirect_is_deferred_and_verified_mirror_reused(self):
        redirect = catalog.SnapshotRedirect()
        request = catalog.Request(catalog.MIRROR + '/public')
        def attempt(endpoint):
            if endpoint == catalog.MIRROR:
                redirect.redirect_request(request, None, 308, 'redirect', {}, catalog.HUB + '/public')
            self.assertEqual(endpoint, catalog.MIRRORS[1])
            return 'validated'
        fetch = Mock(side_effect=attempt)
        window = catalog.DownloadWindow()
        for name in ('manifest', 'archive'):
            self.assertEqual(catalog.verified_fetch(catalog.SOURCES, name, fetch, window=window), 'validated')
        self.assertEqual([c.args[0] for c in fetch.call_args_list],
                         [catalog.MIRROR, catalog.MIRRORS[1], catalog.MIRRORS[1]])
        with self.assertRaises(HTTPError):
            redirect.redirect_request(request, None, 302, 'redirect', {}, 'http://invalid.test/')

    def test_mirror_aliases_share_rate_limit(self):
        fetch = Mock(side_effect=[HTTPError('mirror', 429, '', {'Retry-After':'300'}, None), 'ok', 'ok'])
        window = catalog.DownloadWindow()
        for name in ('first', 'second'):
            self.assertEqual(catalog.verified_fetch(catalog.SOURCES, name, fetch, window=window), 'ok')
        self.assertEqual([c.args[0] for c in fetch.call_args_list], [catalog.MIRROR, catalog.HUB, catalog.HUB])

    def test_retry_after_covers_next_file_without_blocking_available_origin(self):
        window = catalog.DownloadWindow()
        hosts = (catalog.MIRROR, catalog.HUB)
        limited = HTTPError(hosts[0], 429, 'busy', {'Retry-After': '30'}, None)
        request = Mock(side_effect=[limited, 'first', 'second', 'third'])
        with patch.object(catalog.time, 'monotonic', return_value=10) as now, patch.object(catalog.time, 'sleep') as sleep:
            self.assertEqual(catalog.verified_fetch(hosts, 'one', request, window=window), 'first')
            self.assertEqual(catalog.verified_fetch(hosts, 'two', request, window=window), 'second')
            now.return_value = 41
            self.assertEqual(catalog.verified_fetch(hosts, 'three', request, window=window), 'third')
            self.assertEqual([c.args[0] for c in request.call_args_list], [hosts[0], hosts[1], hosts[1], hosts[0]])
            sleep.assert_not_called()

    def test_both_rate_limited_recover_or_stop_within_budget(self):
        hosts = (catalog.MIRROR, catalog.HUB)
        limited = lambda host: HTTPError(host, 429, 'busy', {}, None)
        request = Mock(side_effect=[limited(host) for host in hosts] * 4 + ['verified'])
        with patch.object(catalog.time, 'sleep') as sleep:
            self.assertEqual(catalog.verified_fetch(hosts, 'test', request), 'verified')
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [5, 15, 30, 60])
        with patch.object(catalog.time, 'time', return_value=30):
            self.assertEqual(catalog.retry_after({'Retry-After': 'Thu, 01 Jan 1970 00:01:00 GMT'}), 30)
        request = Mock(side_effect=HTTPError('url', 429, 'busy', {'Retry-After': '900'}, None))
        with patch.object(catalog.time, 'sleep') as sleep, self.assertRaises(catalog.SnapshotUnavailable) as error:
            catalog.verified_fetch(hosts, 'test', request)
        sleep.assert_not_called()
        self.assertEqual(request.call_count, 2)
        self.assertIn('HTTP 429', str(error.exception))

    def test_temporary_failure_retries_without_redownloading_permanent_error(self):
        request = Mock(side_effect=[HTTPError('source', 404, 'missing', {}, None),
                                    HTTPError('mirror', 503, 'busy', {}, None), 'ok'])
        with patch.object(catalog.time, 'sleep') as sleep:
            self.assertEqual(catalog.verified_fetch(['source', 'mirror'], 'data', request), 'ok')
        self.assertEqual([c.args[0] for c in request.call_args_list], ['source', 'mirror', 'mirror'])
        sleep.assert_called_once_with(5)

    def test_temporary_failure_reports_only_fixed_endpoint_and_error_class(self):
        request = Mock(side_effect=TimeoutError('internal diagnostic not for publication'))
        with patch.object(catalog.time, 'sleep'), self.assertRaises(catalog.SnapshotUnavailable) as error:
            catalog.verified_fetch([catalog.MIRROR], 'data', request)
        self.assertEqual(request.call_count, 5)
        self.assertIn('hf-mirror.com TimeoutError', str(error.exception))
        self.assertNotIn('diagnostic', str(error.exception))

    def test_truncated_archive_retries_in_empty_staging(self):
        with TemporaryDirectory() as tmp, patch.object(catalog.time, 'sleep'):
            target = Path(tmp) / 'test.tar.gz'
            expected = {'size': 4, 'sha256': hashlib.sha256(b'good').hexdigest()}
            with patch.object(catalog, 'urlopen', side_effect=[BytesIO(b'go'), BytesIO(b'good')]):
                catalog.fetch_archive('test', target, expected, [catalog.MIRROR])
            self.assertEqual(target.read_bytes(), b'good')
            self.assertEqual(list(target.parent.iterdir()), [target])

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
            with patch.object(catalog, 'urlopen', side_effect=[BytesIO(b'bad!'), BytesIO(b'evil')]) as get:
                with self.assertRaisesRegex(catalog.SnapshotUnavailable, 'checksum mismatch'):
                    catalog.fetch_archive('test', path, expected, (catalog.HUB, catalog.MIRROR))
                self.assertEqual(get.call_count, 2)
            self.assertFalse(path.exists())
            with patch.object(catalog, 'urlopen', side_effect=[TimeoutError(), BytesIO(b'good')]):
                source = catalog.fetch_archive('test', path, expected, (catalog.HUB, catalog.MIRROR))
            self.assertEqual(source, catalog.MIRROR)
            self.assertEqual(path.read_bytes(), b'good')

    def test_index_fallback(self):
        egress = Mock()
        egress.args.return_value = ['--network', 'isolated']
        tuna, cloud, official_url = official.PACKAGE_INDEXES
        timings = {official_url: 0.01, tuna: None, cloud: 0.23, 'https://unlisted.invalid': 0.1}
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
