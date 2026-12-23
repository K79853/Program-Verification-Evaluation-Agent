import io
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from verification import candidate, catalog, source
from verification.index_sources import build_index
from verification.submission import stage_repository
from test_submission import tar_bytes


class SourceIndexTests(TestCase):
    def test_every_sdk_task_is_recognized_by_commit_and_has_a_unique_fingerprint(self):
        official = catalog.official_instances()
        self.assertEqual(200, len(official))
        self.assertEqual(official.keys(), candidate.TREES.keys())
        repo = Mock()
        digests = set()
        for task, record in candidate.TREES.items():
            with self.subTest(task=task):
                self.assertEqual(task, candidate.identify(repo, official[task]['commit']))
                self.assertRegex(record['sha256'], r'^[0-9a-f]{64}$')
                self.assertNotIn(record['sha256'], digests)
                digests.add(record['sha256'])
        repo.source_archive.assert_not_called()

    def test_rebuilt_index_identifies_reimport_and_rejects_wrong_revision(self):
        task = 'svenstaro__miniserve.8449e8b'
        revision = catalog.official_instances()[task]['commit']
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / (task + '.tgz')
            with tarfile.open(path, 'w:gz', pax_headers={'comment': revision}) as archive:
                entry = tarfile.TarInfo('original/main.rs')
                entry.size = 2
                archive.addfile(entry, io.BytesIO(b'hi'))
            with self.assertRaisesRegex(ValueError, 'wrong source revision'):
                build_index(path.parent, {task: {'commit': 'f' * 40}})
            index = build_index(path.parent, {task: {'commit': revision}})
        with patch.dict(candidate.TREES, index, clear=True):
            repo = Mock()
            repo.source_archive.return_value = tar_bytes({'import/main.rs': b'hi'})
            self.assertEqual(task, candidate.identify(repo, 'a' * 40))
            repo.source_archive.return_value = tar_bytes({'import/main.rs': b'no'})
            self.assertIsNone(candidate.identify(repo, 'a' * 40))

    def test_large_upstream_excluded_from_solution_and_candidate_limits_unchanged(self):
        plan = {'action': 'evaluate', 'commit': 'a' * 40, 'source_dir': 'solution', 'upstream_commit': 'b' * 40}
        repo = Mock()
        files = {'r/big.dat': b'x' * 90, 'r/solution/compile.sh': b'build', 'r/solution/main': b'hello'}
        repo.source_archive.return_value = tar_bytes(files)
        with TemporaryDirectory() as tmp, patch.object(source, 'MAX_SOURCE', 16), patch.object(source, 'MAX_FILES', 2):
            out = Path(tmp)
            stage_repository(repo, plan, out)
            repo.source_archive.assert_called_with(plan['commit'], with_reference=True)
            with tarfile.open(out / 'submission.tar.gz') as archive:
                self.assertEqual(['compile.sh', 'main'], archive.getnames())
            for change in ({'r/solution/main': b'z' * 17}, {'r/solution/third': b'x'}):
                repo.source_archive.return_value = tar_bytes({**files, **change})
                with self.assertRaisesRegex(ValueError, 'Candidate directory'):
                    stage_repository(repo, plan, out)
            with patch.object(source, 'MAX_CHECKOUT_SOURCE', 40):
                with self.assertRaisesRegex(ValueError, 'repository archive'):
                    stage_repository(repo, plan, out)
