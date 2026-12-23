import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from verification import diagnosis
from verification.failure_groups import group_cases, plan_batches
from verification.failure_analysis import issue_feedback, make_analysis, official_comment, write_analysis
from verification.suites import ModelError


def case(i, message=None):
    return dict(id=f'abcde1234567/tests.feature.test_{i}', status='failure',
                message=message if message is not None else f'error number {i}')


def finding(*numbers):
    return dict(cases=list(numbers), category='实现缺陷', observation='输出内容不一致', cause='可能使用了错误路径',
                fix='检查默认配置目录', verify='检查路径是否相同')


class GroupTest(unittest.TestCase):
    def test_weak_exit_codes_keep_context_and_strong_errors_cross_categories(self):
        cases = [case(i, 'assert 1 == 0') for i in range(7)]
        details = {c['id']: "E   assert 1 == 0\nE   stderr=b\"No module named 'toml'\")" for c in cases[:3]}
        cases[1]['group'] = 'other'
        cases[2]['status'] = 'system_error'
        details[cases[3]['id']] = "E   No module named 'parser'"
        cases[4]['message'] = 'Failed: Timeout (>5s)'
        groups = group_cases(cases, details)
        self.assertEqual([len(g) for g in groups], [2, 1, 1, 1, 1, 1])
        self.assertEqual(groups[0], cases[:2])
        self.assertIn([cases[4]], groups[:4])

    def test_measured_differences_keep_units_module_and_direction(self):
        cases = [case(i) for i in range(5)]
        cases[-1]['id'] = 'abcde1234567/tests.elsewhere.test_x'
        details = {c['id']: f'E   - {left}\nE   + {right}' for c, (left, right) in zip(cases, [
            ('a 12 B', 'a 24 B'), ('b 40 B', 'b 88 B'), ('a 24 B', 'a 12 B'),
            ('a 12 B', 'a 24 KiB'), ('a 12 B', 'a 24 B')])}
        groups = group_cases(cases, details)
        self.assertIn(cases[:2], groups)
        self.assertEqual(len(groups), 4)

    def test_diverse_representatives_and_no_extra_samples_before_full_coverage(self):
        groups = [[case(i, "No module named 'missing'") for i in range(100)], [case(101)]]
        rows, = plan_batches(groups)
        self.assertEqual([r['group_size'] for r in rows], [100, 100, 100, 1])
        self.assertEqual(len({r['id'] for r in rows}), 4)
        batches = list(plan_batches(groups + [[case(i)] for i in range(102, 121)]))
        self.assertEqual([len(b) for b in batches], [20, 1])
        self.assertEqual({r['group_number'] for b in batches for r in b}, set(range(1, 22)))

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.llm = dict(model='test', base_url='https://example.invalid', api_key='unused-model-key')

    def run_model(self, cases, responses):
        analysis = make_analysis(dict(task='sample__test.0000000', test_revision='b'*40, status='scored',
            passed=10, total=10+len(cases), failed_tests=cases), 'owner/project', 2, 'a'*40)
        with patch.object(diagnosis, 'model_json', side_effect=responses) as model:
            analysis['diagnosis'] = diagnosis.diagnose(self.out, analysis, {'action':'evaluate'}, self.llm)
        return analysis, model

    def test_all_ids_preserved_but_not_copied_into_feedback_marker(self):
        def respond(llm, system, prompt, **opts):
            rows = json.loads(prompt)['failures']
            self.assertEqual([r['number'] for r in rows], list(range(1, 21)))
            opts['trace']['usage'] = {'total_tokens': 42}
            return {'findings':[finding(*range(1, 21))]}, opts['trace']['usage']
        data, model = self.run_model([case(i) for i in range(300)], respond)
        d = data['diagnosis']
        self.assertEqual((model.call_count, d['sampled'], d['scanned']), (3, 60, 300))
        self.assertEqual((d['similar_count'], d['groups_cited']), (60, 60))
        self.assertEqual(d['usage_total']['total_tokens'], 126)
        self.assertEqual(len({i for f in d['findings'] for i in f['case_ids']}), 60)
        self.assertIn('仅提交了 60 组', official_comment(data, '1.2.5', 2))
        write_analysis(self.out, data)
        with ZipFile(self.out/'failure-analysis.zip') as z:
            doc = json.loads(z.read('failure-analysis.json'))
            self.assertEqual(len(doc['diagnosis']['groups']), 300)
            self.assertEqual(len(doc['failed_tests']), 300)
        marker = issue_feedback(data).split()[2]
        self.assertLessEqual(len(marker), 32768)
        meta = json.loads(base64.b64decode(marker))['diagnosis']
        self.assertNotIn('groups', meta)
        self.assertNotIn('findings', meta)

    def test_partial_success_and_one_shared_retry(self):
        fail = ModelError('parse', 'invalid_json')
        data, model = self.run_model([case(i) for i in range(41)],
            [fail, ({'findings':[finding(1)]}, {}), fail])
        d = data['diagnosis']
        self.assertEqual(d['status'], 'ready')
        self.assertEqual(d['stopped_batch'], 2)
        self.assertEqual(model.call_count, 3)
        self.assertEqual(d['groups_cited'], 1)
        self.assertEqual(d['groups_sent'], 40)
        comment = official_comment(data, '1.2.5', 2)
        self.assertIn('第 2 批诊断未完成', comment)
        self.assertIn('10/51', comment)

    def test_preview_cap_does_not_drop_valid_findings_or_relax_safety(self):
        many = {'findings':[finding(i) for i in range(1, 7)]}
        data, _ = self.run_model([case(i) for i in range(6)], [(many,{})])
        self.assertEqual(len(data['diagnosis']['findings']), 6)
        comment = official_comment(data, '1.2.5', 2)
        self.assertEqual(comment.count('可能原因'), 4)
        self.assertIn('另有 2 条诊断建议，与完整用例和断言一并收录在附件', comment)
        self.assertEqual(comment.count('failure-analysis.zip'), 1)
        self.assertNotIn('实现缺陷 ·', comment)
        write_analysis(self.out, data)
        self.assertEqual((self.out/'failure-analysis.md').read_text().count('可能原因'), 6)
        many['findings'][-1]['fix'] = '@user do not allow'
        data, _ = self.run_model([case(i) for i in range(6)], [(many,{})])
        self.assertEqual(data['diagnosis']['attempts'][0]['code'], 'unsafe_text')
        self.assertNotIn('findings', data['diagnosis'])

    def test_deduplicate_cited_groups_across_findings(self):
        data, _ = self.run_model([case(i, 'same error') for i in range(31)],
                                 [({'findings':[finding(1), finding(2,3)]}, {})])
        d = data['diagnosis']
        self.assertEqual((d['groups_cited'], d['similar_count'], d['sampled']), (1, 31, 3))
        self.assertEqual(sum(f['similar_count'] for f in d['findings']), 3)

    def test_unmentioned_frequent_group_is_not_claimed_as_analyzed(self):
        cases = [case(i, 'same error') for i in range(40)] + [case(41)]
        data, _ = self.run_model(cases, [({'findings':[finding(4)]}, {})])
        comment = official_comment(data, '1.2.5', 2)
        self.assertIn('### AI 诊断与修复建议\n', comment)
        self.assertNotIn('取样', comment)
        self.assertIn('1 组高频现象未获具体建议', comment)
        self.assertIn('40 项', comment)
        self.assertEqual(data['diagnosis']['similar_count'], 1)

    def test_shared_deadline_does_not_discard_completed_batch(self):
        with patch.object(diagnosis.time, 'monotonic', side_effect=[0, 0, 0, 44.5, 44.5]):
            data, model = self.run_model([case(i) for i in range(21)], [({'findings':[finding(3)]}, {})])
        self.assertEqual(model.call_count, 1)
        d = data['diagnosis']
        self.assertEqual(d['stopped_batch'], 2)
        self.assertEqual(d['retry_skipped'], 'budget')
        self.assertEqual(d['groups_sent'], 20)
        self.assertEqual(d['sampled'], 20)
        self.assertEqual(d['status'], 'ready')
