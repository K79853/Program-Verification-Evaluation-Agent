import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from test_issue import native_pr_event, repository
from verification import evidence, portable_image, runtime


class EphemeralTests(unittest.TestCase):
    def test_incomplete_and_crashed_portable_jobs_release_all_private_files(self):
        for crash in [False, True]:
            with self.subTest(crash=crash), TemporaryDirectory() as folder:
                out = Path(folder)
                ref = 'programbench/sample@sha256:' + 'a' * 64
                def prepare(cache, pin):
                    for name in ('official.sqfs', 'official.ext4', 'layer'):
                        (cache / name).touch()
                    (cache / 'image.json').write_text(json.dumps({'ref': pin}))
                    if crash:
                        raise RuntimeError('download interrupted')
                with (patch.object(portable_image, 'official_ref', return_value=ref),
                      patch.object(portable_image, 'prepare_blobs'),
                      patch.object(portable_image, 'prepare_image', prepare)):
                    job = portable_image.PortableResources(out, 'sample', ref, out)
                    if crash:
                        with self.assertRaises(RuntimeError), job.lease():
                            self.fail('job should not start')
                    else:
                        with job.lease():
                            portable_image.expire(out)
                            self.assertTrue(job.cache.exists())
                            job.summary = {'status': 'incomplete'}
                self.assertFalse(job.cache.exists())
                self.assertFalse((job.folder / 'lease.json').exists())
                self.assertEqual(json.loads((out / 'resources.json').read_text())['state'], 'released')

    def test_early_official_failure_never_uploads_a_resource_report(self):
        with TemporaryDirectory() as folder:
            out = Path(folder)
            (out / 'plan.json').write_text('{"action":"evaluate"}')
            (out / 'resources.json').write_text('{}')
            self.assertIsNone(evidence.package(out))

    def test_retry_upload_before_ack_and_remove_private_workspace(self):
        repo = repository()
        repo.reply.return_value = 123
        uploads, roots = [], []
        def handle(event, *args):
            out = runtime.event_directory(7, 9, 40)
            out.mkdir(parents=True, exist_ok=True)
            roots.append(runtime.state_directory())
            (out / 'summary.json').write_text('{"passed":1}')
            (out / 'secret.log').write_text('private')
            (out / 'failure-analysis.zip').touch()
            return {'summary': '1/2', 'status': 'scored'}
        def upload(comment, path):
            self.assertEqual(123, comment)
            if not uploads:
                uploads.append('retry')
                raise OSError('transport')
            if path.name == 'evaluation-evidence.zip':
                with ZipFile(path) as archive:
                    self.assertEqual(archive.namelist(), ['summary.json'])
            uploads.append(path.name)
        repo.attach_report.side_effect = upload
        with (patch.object(runtime, 'handle', handle),
              patch.object(runtime, 'context', return_value=(repo, 7, 9, 'evaluation-bot')),
              patch.object(runtime.time, 'sleep'),
              patch.object(runtime.RUNTIME, 'ack') as ack,
              patch.object(runtime.RUNTIME, 'fail') as fail):
            runtime.process_event(native_pr_event('/evaluate'))
        repo.reply.assert_called_once()
        self.assertEqual(uploads, ['retry', 'failure-analysis.zip', 'evaluation-evidence.zip'])
        ack.assert_called_once()
        fail.assert_not_called()
        self.assertEqual(len(set(roots)), 1)
        self.assertFalse(roots[0].exists())

    def test_failed_transport_releases_event_files(self):
        roots = []
        def disconnected(event):
            roots.append(runtime.state_directory())
            raise OSError('transport')
        with (patch.object(runtime, 'complete_event', disconnected),
              patch.object(runtime.time, 'sleep'),
              patch.object(runtime.RUNTIME, 'fail') as fail):
            runtime.process_event({'event_id': 7})
        fail.assert_called_once()
        self.assertEqual(len(roots), 3)
        self.assertFalse(roots[0].exists())

    def test_suite_can_be_restored_from_scoped_bot_after_a_restart(self):
        repo = Mock()
        reply = {'kind': 'repository_campaign', 'status': 'admitted', 'run': 'run-7'}
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            for name in evidence.SUITE:
                (out / name).write_text(json.dumps(reply if name == 'reply.json' else {}))
            archive = evidence.package(out).read_bytes()
            marker = evidence.suite_marker(out, 7, reply)
        comment = {'id': 21, 'user': {'login': 'bot'}, 'body': marker + '\n<!-- evaluate-agent:event:7 -->'}
        repo.api.return_value = [comment]
        repo.evidence.return_value = archive
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.assertIsNone(evidence.restore(repo, 1, 'other', folder, 8, 7))
            self.assertIsNone(evidence.restore(repo, 1, 'bot', folder, 7, None))
            self.assertIsNone(evidence.restore(repo, 1, 'bot', folder, 8, 6))
            prior = evidence.restore(repo, 1, 'bot', folder, 8, None)
            self.assertEqual(json.loads((prior / 'reply.json').read_text()), reply)
            repo.evidence.return_value = archive + b'tampered'
            with self.assertRaisesRegex(ValueError, '校验'):
                evidence.restore(repo, 1, 'bot', folder, 8, 7)

    def test_uml_keeps_lower_only_and_recreates_work_disk(self):
        ref = 'programbench/sample@sha256:' + 'b' * 64
        def prepare(cache, pin):
            self.assertFalse((cache / 'official.ext4').exists())
            (cache / 'official.ext4').write_bytes(b'private')
            (cache / 'official.sqfs').write_bytes(b'lower')
            (cache / 'image.json').write_text(json.dumps({'ref': pin}))
        with (TemporaryDirectory() as folder, patch.object(portable_image, 'official_ref', return_value=ref),
              patch.object(portable_image, 'prepare_blobs'), patch.object(portable_image, 'prepare_image', prepare)):
            for passed in (1, 2):
                job = portable_image.PortableResources(folder, 'sample', ref, Path(folder))
                with job.lease():
                    job.summary = dict(kind='programbench_evaluation', status='scored', passed=passed,
                                       observed=2, total=2, fully_resolved=passed == 2)
                self.assertFalse((job.cache / 'official.ext4').exists())
                self.assertEqual((job.cache / 'official.sqfs').exists(), passed == 1)
