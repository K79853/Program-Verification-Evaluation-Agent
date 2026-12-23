import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from verification import lifecycle as lc

PIN = 'programbench/sample@sha256:' + 'a' * 64
IMAGE = 'sha256:' + 'a' * 64
PASS = dict(kind='programbench_evaluation', status='scored', passed=3, total=3, observed=3, fully_resolved=True)


class ResourceTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.images = {}
        self.clock = 100
        self.busy = False
        self.calls = []
        for ctx in (patch.object(lc, 'official_ref', return_value=PIN),
                    patch.object(lc, 'docker', side_effect=self.docker),
                    patch.object(lc.time, 'time', side_effect=lambda: self.clock)):
            ctx.start()
            self.addCleanup(ctx.stop)

    def docker(self, *args, **kwargs):
        self.calls.append(args)
        if args[0] == 'info':
            return b'engine'
        if args[:2] == ('image', 'inspect'):
            ref = args[-1]
            if ref not in self.images:
                raise subprocess.CalledProcessError(1, 'docker', stderr=b'No such image')
            return json.dumps([{'Id': self.images[ref], 'RepoTags': list(self.images),
                                'RepoDigests': [PIN]}]).encode()
        if args[:2] == ('image', 'rm'):
            self.assertNotIn('-f', args)
            del self.images[args[-1]]
        elif args[0] == 'pull':
            self.images[args[-1]] = IMAGE
        elif args[0] == 'tag':
            self.images[args[-1]] = args[1]
        elif args[0] == 'ps':
            return b'busy' if self.busy else b''
        elif args[1] == 'ls':
            if args[0] == 'image' and '--filter' not in args:
                return '\n'.join(self.images.values()).encode()
        else:
            self.fail(str(args))
        return b''

    def run_for(self, pr=2):
        out = self.root / 'state' / 'repositories' / '12' / f'issue-{pr}' / f'run-{len(self.calls)}'
        out.mkdir(parents=True)
        return lc.Resources(self.root, 'sample', None, out)

    def test_complete_score_only(self):
        for change in ({'status':'incomplete'}, {'observed':2}, {'missing':['case']},
                       {'warnings':1}, {'fully_resolved':False}, {'branch_errors':['x']}, {'passed':2}):
            self.assertFalse(lc.all_pass({**PASS, **change}))
        self.assertFalse(lc.all_pass({}))

    def test_failed_score_and_pack_release_immediately(self):
        for status in ('incomplete', 'build_failed', 'scored', 'packed'):
            with self.subTest(status=status):
                with self.run_for().lease() as job:
                    job.sdk_tag()
                    job.cache.mkdir()
                    (job.cache / 'blob').write_text('test')
                    job.summary = {'status': status}
                    lc.sweep(self.root, self.clock + 99)
                    self.assertTrue(job.cache.exists())
                self.assertFalse(job.cache.exists())
                self.assertFalse(self.images)
                self.assertTrue((job.out / 'resources.json').is_file())

    def test_respects_preexisting_active_lease(self):
        with self.run_for().lease() as job:
            job.record['leases']['other'] = self.clock + 17
        self.assertIn(PIN, self.images)
        lc.sweep(self.root, self.clock + 17)
        self.assertFalse(self.images)

    def test_preexisting_image_and_foreign_tag_untouched(self):
        self.images[PIN] = IMAGE
        with self.run_for().lease() as a:
            tag = a.sdk_tag()
            self.images[tag] = 'different'
            a.summary = PASS
        self.assertEqual(self.images, {PIN: IMAGE, tag: 'different'})

    def test_tag_added_after_pull_and_live_container_protect_image(self):
        with self.run_for().lease() as a:
            self.busy = True
            a.summary = PASS
        self.assertIn(PIN, self.images)
        self.busy = False
        self.images['owner:tag'] = IMAGE
        lc.sweep(self.root)
        self.assertEqual(self.images, {PIN:IMAGE, 'owner:tag':IMAGE})

    def test_worker_crash_and_failed_delete_retry(self):
        with (self.assertRaises(RuntimeError), patch.object(lc, 'remove_ref', side_effect=OSError),
              self.run_for().lease() as a):
            a.sdk_tag()
            raise RuntimeError('stopped')
        self.assertIn(PIN, self.images)
        with patch.object(lc, 'remove_ref', side_effect=OSError):
            lc.sweep(self.root, 150)
        self.assertIn(PIN, self.images)
        lc.sweep(self.root, 155)
        self.assertFalse(self.images)

    def test_inspect_error_does_not_turn_existing_image_into_owned_resource(self):
        error = subprocess.CalledProcessError(1, 'docker', stderr=b'daemon offline')
        with patch.object(lc, 'docker', side_effect=error), self.assertRaises(subprocess.CalledProcessError):
            lc.inspect_image(PIN)

    def test_failed_evaluation_keeps_only_inputs_and_releases_per_pr(self):
        failed = dict(PASS, passed=2, fully_resolved=False)
        for pr in [2, 3]:
            with self.run_for(pr).lease() as job:
                tag = job.sdk_tag()
                job.cache.mkdir(exist_ok=True)
                (job.cache / 'blobs').mkdir(exist_ok=True)
                (job.cache / 'official.ext4').touch()
                job.summary = failed
            self.assertNotIn(tag, self.images)
            self.assertFalse((job.cache / 'official.ext4').exists())
            self.assertTrue((job.cache / 'blobs').is_dir())
        for pr in [2, 3]:
            with self.run_for(pr).lease() as job:
                self.assertFalse(job.audit['pulled'])
                job.summary = PASS
            self.assertEqual(PIN in self.images, pr == 2)
        self.assertFalse(job.cache.exists())

    def test_only_source_failure_extends_expiry(self):
        with patch.dict(os.environ, VE_EVALUATE_CACHE_TTL='60'):
            with self.run_for().lease() as job:
                job.summary = dict(PASS, status='incomplete', error_code='compile_failed')
            self.assertEqual(160, job.audit['cleanup']['expires'])
            self.clock = 150
            with self.run_for().lease() as job:
                job.summary = dict(PASS, status='incomplete', error_code='evaluation_worker_timeout')
            self.assertEqual(160, job.audit['cleanup']['expires'])
            lc.sweep(self.root, 160)
            self.assertFalse(self.images)

    def test_zero_ttl_or_oversized_cache(self):
        for config in ({'VE_EVALUATE_CACHE_TTL': '0'}, {'VE_EVALUATE_CACHE_MAX_BYTES': '1'}):
            with patch.dict(os.environ, config), self.run_for().lease() as job:
                folder = job.cache / 'blobs'
                folder.mkdir(parents=True)
                (folder / 'input').write_bytes(b'xx')
                job.summary = dict(PASS, passed=2, fully_resolved=False)
            self.assertFalse(self.images)
            self.assertFalse(job.cache.exists())

    def test_evict_oldest_unlocked_lease_and_keep_an_active_job(self):
        with patch.dict(os.environ, VE_EVALUATE_CACHE_MAX_BYTES='3'):
            root = lc.engine_root(self.root)
            for i in range(3):
                folder = root / str(i)
                folder.mkdir(parents=True)
                lc.write(folder / 'state.json', dict(leases={'x': 200}, pending=[], used=i, bytes=2))
            with lc.locked(root / '0'):
                lc.sweep(self.root)
                self.assertTrue((root / '0/state.json').exists())
                self.assertFalse((root / '1/state.json').exists())
                self.assertTrue((root / '2/state.json').exists())
