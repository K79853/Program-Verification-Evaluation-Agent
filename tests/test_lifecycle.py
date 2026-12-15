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
                    patch.object(lc.time, 'time', side_effect=lambda: self.clock),
                    patch.dict(os.environ, VE_RESOURCE_TTL_SECONDS='20')):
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

    def test_retention_refresh_restart_and_expiry(self):
        with self.run_for().lease() as first:
            tag = first.sdk_tag()
            first.cache.mkdir()
            (first.cache / 'blob').write_text('test')
        self.clock += 17
        with self.run_for().lease() as second:
            self.assertEqual(tag, second.sdk_tag())
            self.clock += 60
            lc.sweep(self.root)
            self.assertTrue(first.cache.exists())
        lc.sweep(self.root, self.clock + 19)
        self.assertIn(PIN, self.images)
        lc.sweep(self.root, self.clock + 20)
        self.assertFalse(self.images)
        self.assertFalse(first.cache.exists())
        self.assertTrue((first.out / 'resources.json').is_file())

    def test_shared_ref_released_only_after_last_client(self):
        with self.run_for(3).lease() as a:
            tag = a.sdk_tag()
        with self.run_for(4).lease() as b:
            b.summary = PASS
        self.assertIn(tag, self.images)
        with self.run_for(3).lease() as a:
            a.summary = PASS
        self.assertEqual({}, self.images)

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
        with self.assertRaises(RuntimeError), self.run_for().lease() as a:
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
