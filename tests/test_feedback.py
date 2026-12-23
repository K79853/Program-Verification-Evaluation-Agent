from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from verification import runtime
from verification.failure_analysis import make_analysis, official_comment, previous_failures, write_analysis

BASE = dict(task='mibk__dupl.1bf052b', test_revision='b' * 40, status='scored', passed=10, total=40)


def analysis(failures, **changes):
    rows = [dict(id=f'123456789abc/suite.test_{n}', status='failure',
                 message='assert 2 == 1 | `<tag>` @DSH') for n in failures]
    summary = {**BASE, 'passed': 40-len(rows), 'failed_tests': rows, **changes}
    return make_analysis(summary, 'owner/task', 7, 'a' * 40)


class Feedback(unittest.TestCase):
    def test_script_evidence_remains_in_feedback_only(self):
        script = dict(path='loop', sha256='e' * 64)
        for failures in ([], [1]):
            value = analysis(failures, source=dict(script=script, linked_issue=4),
                             built_executable_sha256=script['sha256'])
            text = official_comment(value, '1.2.5', 7)
            self.assertEqual(value['script'], script)
            self.assertEqual(value['linked_issue'], 4)
            self.assertEqual(value['executable_sha256'], script['sha256'])
            for detail in (value['task'], '候选脚本', '工单 #4', 'SHA-256', script['sha256'], '请求 DSH'):
                self.assertNotIn(detail, text)
            self.assertIn('被测 PR #7', text)
            self.assertIn('ProgramBench 1.2.5', text)
            self.assertNotIn('再次评测', text)
            if failures:
                self.assertTrue(text.endswith('完整用例和断言见附件 `failure-analysis.zip`。'))

    def test_delta_uses_full_bound_archive_even_if_marker_is_sampled(self):
        with TemporaryDirectory() as folder:
            out = Path(folder)
            old = analysis(range(30))
            write_analysis(out, old)
            message = runtime.issue_result(out, 'prior')
            raw = (out / 'failure-analysis.zip').read_bytes()
        repo = Mock()
        repo.api.side_effect = lambda path: ([{'sha': 'a'*40}] if '/commits?' in path else
                                            [dict(id=12, user={'login': 'bot'}, body=message)])
        repo.evidence.return_value = raw
        current = dict(analysis(range(3, 32)), candidate_commit='c'*40)
        prior = previous_failures(repo, current, 'bot', 13)
        text = official_comment(current, '1.2.5', 7, prior)
        self.assertIn('修复 **3** 项', text)
        self.assertIn('新增失败 **2** 项', text)
        self.assertNotIn('@DSH', text)
        self.assertNotIn('123456789abc', text)
        self.assertNotIn('evaluation-evidence', text)
        self.assertIsNone(previous_failures(repo, current, 'other', 13))
        self.assertIsNone(previous_failures(repo, old, 'bot', 13))
        self.assertIsNone(previous_failures(repo, current, 'bot', 12))
        self.assertIsNone(previous_failures(repo, dict(current, test_revision='f'*40), 'bot', 13))
        repo.evidence.return_value = raw + b'changed'
        self.assertIsNone(previous_failures(repo, current, 'bot', 13))

    def test_incomplete_reason_without_fabricated_failures(self):
        for code, reason in [('evaluation_worker_timeout', '超过两小时'),
                             ('evaluation_worker_failed', '异常退出'), (None, '缺失结果 2 项')]:
            with self.subTest(code=code):
                value = analysis([], status='incomplete', passed=0, missing=['a', 'b'], error_code=code)
                text = official_comment(value, '1.2.5', 7)
                self.assertFalse(value['failed_tests'])
                self.assertIn(reason, text)
                self.assertNotIn('0/40', text)
                self.assertNotIn('DSH 修复', text)
                self.assertNotIn('修复代码问题后', text)

    def test_compiler_and_attachments(self):
        for mode in ['pass', 'compile', 'failure']:
            with self.subTest(mode=mode), TemporaryDirectory() as folder, patch.object(runtime, 'state_directory', return_value=Path(folder)):
                out = runtime.event_directory(2, 7, 11)
                out.mkdir(parents=True)
                (out / 'summary.json').write_text('{}')
                if mode == 'compile':
                    (out / 'evaluation.json.gz').write_bytes(b'log')
                    data = analysis([], passed=0, status='incomplete', error_code='compile_failed',
                                    failed_tests=[dict(id=str(i), status='not_run') for i in range(40)],
                                    compiler='missing main')
                    self.assertFalse(data['failed_tests'])
                else:
                    data = analysis([1] if mode == 'failure' else [])
                data = write_analysis(out, data)
                text = official_comment(data, '1.2.5', 7, {'a'})
                if mode == 'compile':
                    self.assertIn('missing main', text)
                    self.assertNotIn('0/40', text)
                    self.assertNotIn('构建和运行日志', text)
                    self.assertNotIn('failure-analysis.zip', text)
                    self.assertNotIn('再次评测', text)
                elif mode == 'failure':
                    self.assertIn('完整用例和断言见附件', text)
                report = dict(kind='programbench_evaluation', summary=text)
                repo = Mock()
                repo.reply.return_value = 19
                uploads = []
                def upload(comment, path):
                    self.assertEqual(comment, 19)
                    self.assertEqual(path.name, 'failure-analysis.zip')
                    with ZipFile(path) as bundle:
                        self.assertIn('failure-analysis.json', bundle.namelist())
                    if not uploads:
                        uploads.append('retry')
                        raise OSError()
                    uploads.append('ok')
                repo.attach_report.side_effect = upload
                if mode != 'pass':
                    with self.assertRaises(OSError):
                        runtime.publish((repo, 2, 7, 'bot'), 11, report)
                runtime.publish((repo, 2, 7, 'bot'), 11, report)
                repo.reply.assert_called_once()
                self.assertEqual(uploads, [] if mode == 'pass' else ['retry', 'ok'])
                self.assertFalse((out / 'evaluation-evidence.zip').exists())
