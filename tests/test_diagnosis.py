import gzip
import io
import json
from pathlib import Path
import ssl
import tarfile
from tempfile import TemporaryDirectory
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch
from zipfile import ZipFile

from verification import diagnosis
from verification.catalog import digest
from verification.failure_analysis import make_analysis, official_comment, write_analysis
from verification.submission import SUBMISSION


class DiagnosisTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.llm = dict(api_key='private-model-token', model='test', base_url='https://example.invalid')
        self.plan = dict(action='evaluate', source_dir='solution', diagnosis_request='要求保持空行')
        self.branch = 'feedface1234'
        self.key = self.branch + '/suite.test_blank'
        self.analysis = make_analysis(dict(task='example__cli.0000000', test_revision='b'*40,
            status='scored', passed=9, total=10, failed_tests=[dict(id=self.key, status='failure',
            message='assert stdout == expected')]), 'owner/project', 2, 'a'*40)
        self.finding = dict(cases=[1], category='实现缺陷', observation='空行丢失。', cause='可能过滤了空字符串。',
                            fix='保留空行并检查末尾换行。', verify='比较连续空行输入输出。')
        self.response = dict(findings=[self.finding])

    def diagnose(self):
        return diagnosis.diagnose(self.out, self.analysis, self.plan, self.llm)

    def test_diagnosis_classes_are_bounded(self):
        rows = [{'id': self.key}]
        for category in ('实现缺陷', '前提冲突', '环境问题', '证据不足'):
            with patch.dict(self.finding, category=category):
                self.assertEqual(diagnosis.validate(self.response, rows)[0]['category'], category)
        for category in (None, '自行跳过用例', '@reviewer'):
            with patch.dict(self.finding, category=category), self.assertRaises(diagnosis.ModelError):
                diagnosis.validate(self.response, rows)

    def test_diagnosis_tags_stay_in_attachment_only(self):
        for category in ('实现缺陷', '前提冲突', '环境问题', '证据不足'):
            with (self.subTest(category=category), patch.dict(self.finding, category=category,
                  cause=category + '：请核对输入是否包含空行。'),
                  patch.object(diagnosis, 'model_json', return_value=(self.response, {}))):
                data = write_analysis(self.out, {**self.analysis, 'diagnosis': self.diagnose()})
                comment = official_comment(data, '1.2.5', 2)
                self.assertNotIn(category, comment)
                self.assertIn('**1.** `test_blank`', comment)
                self.assertIn('请核对输入是否包含空行。', comment)
                self.assertIn('| 分类 |', comment)
                with ZipFile(self.out/'failure-analysis.zip') as archive:
                    doc = json.loads(archive.read('failure-analysis.json'))
                    self.assertEqual(doc['diagnosis']['findings'][0]['category'], category)
                    self.assertIn(category + ' · ', archive.read('failure-analysis.md').decode())

    def test_reject_test_changes_in_any_field_and_request_a_correction(self):
        for key, advice in (
            ('observation', '建议修改官方测试的预期输出。'),
            ('cause', '应将断言从相等改为包含。'),
            ('fix', '保留候选行为，并让测试显式隔离资源或改用不存在的目录。'),
            ('verify', '跳过失败的用例后再验证。'),
            ('fix', 'Update the official tests to accept this result.'),
            ('fix', '应使用与资源可用性一致的非零错误断言。'),
            ('verify', '删除或移动资源目录后运行程序。'),
            ('fix', '在官方测试中显式设置资源路径。'),
            ('fix', '建议调整 ProgramBench 的测试脚本。'),
        ):
            bad = {'findings': [{**self.finding, key: advice}]}
            with (self.subTest(advice=advice),
                  patch.object(diagnosis, 'model_json', side_effect=[(bad, {}), (self.response, {})]) as model):
                result = self.diagnose()
                self.assertEqual([a['code'] for a in result['attempts']], ['test_change', 'ok'])
                self.assertIn('仅针对交付物', model.call_args.args[1])
                self.assertNotIn(advice, model.call_args.args[1])
                self.assertNotIn(advice, json.dumps(result, ensure_ascii=False))
                self.assertEqual(result['findings'][0]['fix'], self.finding['fix'])

    def test_repeated_test_change_suggestions_do_not_replace_evidence(self):
        bad = '请放宽官方断言以接受当前输出。'
        with (patch.dict(self.finding, fix=bad),
              patch.object(diagnosis, 'model_json', return_value=(self.response, {})) as model):
            result = self.diagnose()
            self.assertEqual(model.call_count, 2)
        self.assertNotIn('findings', result)
        data = write_analysis(self.out, {**self.analysis, 'diagnosis': result})
        comment = official_comment(data, '1.2.5', 2)
        self.assertIn('9/10', comment)
        self.assertIn('未通过校验', comment)
        self.assertNotIn(bad, comment)
        with ZipFile(self.out/'failure-analysis.zip') as z:
            self.assertNotIn(bad, z.read('failure-analysis.md').decode())
            self.assertEqual(json.loads(z.read('failure-analysis.json'))['failed_tests'], data['failed_tests'])
        with patch.object(diagnosis, 'model_json', return_value=({'advice': bad}, {})):
            recovery = diagnosis.recovery('评测', '中止', 'error', self.llm)
            self.assertNotIn('advice', recovery)

    def test_allow_independent_checks_and_candidate_changes(self):
        for text in ('在独立临时目录复现测试输入，对比参考程序。', '调整候选程序的默认配置，重新运行官方测试。',
                     '补充本地回归测试，核对断言中的退出状态。', '修改项目自己的回归测试文件名，保留所有检查。'):
            with self.subTest(text=text), patch.dict(self.finding, verify=text):
                self.assertEqual(diagnosis.validate(self.response, [{'id': self.key}])[0]['verify'], text)

    def test_binds_to_package_and_uses_only_counted_failures(self):
        junit = self.out / 'junit'
        junit.mkdir()
        xml = b'''<testsuite><testcase classname="suite" name="test_blank"><failure>Assertion A</failure></testcase>
        <testcase classname="suite" name="ignored"><failure>Excluded B</failure></testcase></testsuite>'''
        (junit / (self.branch+'.xml.gz')).write_bytes(gzip.compress(xml))
        with tarfile.open(self.out/SUBMISSION, 'w:gz') as f:
            for k, data in {'main.py': b'print("hello")\npassword="SENSITIVE"',
                            '.env': b'HIDDEN', 'secrets.py': b'NOT_ALLOWED',
                            'vendor/example.c': b'VENDOR', 'result': b'\x7fELF'}.items():
                info = tarfile.TarInfo(k)
                info.size = len(data)
                f.addfile(info, io.BytesIO(data))
        self.analysis.update(submission_sha256=digest(self.out/SUBMISSION))
        original = json.dumps(self.analysis)
        with patch.object(diagnosis, 'model_json', return_value=(self.response, {})) as model:
            self.plan['diagnosis_delivery'] = '交付程序会过滤空行'
            result = self.diagnose()
            model.assert_called_once()
            raw = model.call_args.args[2]
            prompt = json.loads(raw)
            self.assertEqual(prompt['requirement'], self.plan['diagnosis_request'])
            self.assertEqual(prompt['delivery'], self.plan['diagnosis_delivery'])
            self.assertEqual(prompt['failures'][0]['assertion'], 'Assertion A')
            self.assertEqual(prompt['sources'][0]['path'], 'solution/main.py')
            self.assertIn('hello', raw)
            for excluded in ('Excluded B', 'SENSITIVE', 'HIDDEN', 'NOT_ALLOWED', 'VENDOR', self.llm['api_key']):
                self.assertNotIn(excluded, raw)
            self.assertEqual(result['findings'][0]['case_ids'], [self.key])
            self.assertEqual(json.dumps(self.analysis), original)
            self.analysis['submission_sha256'] = '0'*64
            self.assertEqual(self.diagnose()['sources'], 0)

    def test_advice_carried_by_pr_and_zip_without_changing_score(self):
        with patch.object(diagnosis, 'model_json', return_value=(self.response, {})):
            self.analysis['diagnosis'] = self.diagnose()
        write_analysis(self.out, self.analysis)
        comment = official_comment(self.analysis, '1.2.5', 2)
        self.assertIn('9/10', comment)
        self.assertIn(self.finding['fix'], comment)
        self.assertLess(comment.index('| 分类 |'), comment.index('### AI 诊断'))
        self.assertNotIn('关键断言', comment)
        with ZipFile(self.out/'failure-analysis.zip') as z:
            doc = json.loads(z.read('failure-analysis.json'))
            self.assertEqual(doc['diagnosis']['findings'][0]['case_ids'], [self.key])
            self.assertIn(self.finding['cause'], z.read('failure-analysis.md').decode())
            self.assertEqual((doc['passed'], doc['total']), (9, 10))

    def test_incomplete_advice_only_uses_sanitized_stage_and_error(self):
        analysis = make_analysis(dict(task='example__cli.0000000', test_revision='b'*40, status='incomplete',
            error_code='snapshot_unavailable', reason='HTTP 429', passed=0, total=0), 'private/repo', 2, 'c'*40)
        reply = dict(advice='等待下载限流解除后重试同一提交。')
        with patch.object(diagnosis, 'model_json', return_value=(reply, {})) as model:
            analysis['recovery'] = diagnosis.recovery('准备官方测试快照', 'HTTP 429 token=private-model-token',
                                                       'snapshot_unavailable', self.llm, compiler='unused')
            prompt = model.call_args.args[2]
            self.assertIn('HTTP 429', prompt)
            for private in ('unused', 'private-model-token', 'private/repo', 'c'*40):
                self.assertNotIn(private, prompt)
        (self.out / 'console.log').write_text('HTTP 429')
        analysis = write_analysis(self.out, analysis)
        comment = official_comment(analysis, '1.2.5', 2)
        for text in ('未计分', '未执行测试', 'HTTP 429'):
            self.assertIn(text, comment)
        self.assertTrue(comment.endswith('\n\n' + reply['advice']))
        self.assertNotIn('AI 建议', comment)
        self.assertNotIn('failure-analysis.zip', comment)
        with ZipFile(self.out / 'failure-analysis.zip') as archive:
            self.assertEqual(archive.read('logs/console.log'), b'HTTP 429')
            self.assertEqual(json.loads(archive.read('failure-analysis.json'))['recovery'], analysis['recovery'])
            markdown = archive.read('failure-analysis.md').decode()
            self.assertIn(reply['advice'], markdown)
            self.assertNotIn('AI 建议', markdown)
        self.assertNotIn('请排查上述原因', comment)
        self.assertNotIn('0/0', comment)
        self.assertEqual(analysis['status'], 'incomplete')

    def test_unavailable_or_unsafe_recovery_never_claims_model_advice(self):
        for error in [TimeoutError(), ({'advice': '@DSH 请改程序'}, {}), ({'advice':'全部 42/42 已通过'}, {}),
                      ({'advice':'https://example.invalid'}, {}), ({'advice':self.llm['api_key']}, {})]:
            with patch.object(diagnosis, 'model_json', side_effect=[error]):
                result = diagnosis.recovery('准备任务镜像', 'timeout', 'image', self.llm)
                self.assertEqual(result['status'], 'unavailable')
                self.assertNotIn('advice', result)
                self.assertNotIn(self.llm['api_key'], json.dumps(result))
        self.assertEqual(diagnosis.recovery('编译', 'error', 'compile_failed', {}), {'status':'unconfigured'})

    def test_refuses_unbound_or_unsafe_responses(self):
        for change in [dict(cases=[2]), dict(cases=[]), dict(cases=[True]), dict(cases=[1, 1]),
                       dict(fix='@DSH change'), dict(cause='unsafe\x00line'), dict(verify=self.llm['api_key']),
                       dict(passed=10), dict(fix='https://example.invalid')]:
            with patch.object(diagnosis, 'model_json', return_value=({'findings': [{**self.finding, **change}]}, {})):
                self.assertEqual(self.diagnose()['status'], 'unavailable')
        with patch.object(diagnosis, 'model_json', return_value=({'findings': [], 'passed':10}, {})):
            self.assertEqual(self.diagnose()['status'], 'unavailable')

    def test_no_call_for_success_incomplete_replay_or_no_model(self):
        with patch.object(diagnosis, 'model_json') as model:
            for updates in [dict(passed=10), dict(status='incomplete'), dict(failed_tests=[])]:
                with patch.dict(self.analysis, updates):
                    self.assertIsNone(self.diagnose())
            with patch.dict(self.plan, action='replay'):
                self.assertIsNone(self.diagnose())
            self.llm = {}
            self.assertEqual(self.diagnose()['status'], 'unconfigured')
            model.assert_not_called()

    def test_unavailable_model_preserves_score_and_evidence(self):
        with patch.object(diagnosis, 'model_json', side_effect=TimeoutError('private text')):
            self.analysis['diagnosis'] = self.diagnose()
        write_analysis(self.out, self.analysis)
        comment = official_comment(self.analysis, '1.2.5', 2)
        self.assertNotIn('private text', comment)
        self.assertIn('9/10', comment)
        self.assertIn('模型请求失败', comment)
        self.assertNotIn('assert stdout == expected', comment)
        self.assertTrue((self.out/'failure-analysis.zip').exists())

    def test_fair_assertions_across_branches_and_long_diffs(self):
        rows = []
        junit = self.out / 'junit'
        junit.mkdir()
        for index in range(20):
            branch = f'{index:012x}'
            rows.append({'id': branch + '/test.case'})
            text = 'short' if not index else 'x'*2500 + '\nE   assert 1 == 2\n' + 'y'*4000
            xml = f'<testsuite><testcase classname="test" name="case"><failure>{text}</failure></testcase></testsuite>'
            (junit/(branch+'.xml.gz')).write_bytes(gzip.compress(xml.encode()))
        diagnosis.add_junit(self.out, rows)
        sizes = [len(r['assertion']) for r in rows]
        self.assertEqual(sum(sizes), 12000)
        self.assertEqual(rows[0]['assertion'], 'short')
        self.assertLessEqual(max(sizes[1:])-min(sizes[1:]), 1)
        self.assertTrue(all('E   assert 1 == 2' in r['assertion'] for r in rows[1:]))
        one = [{'id': rows[-1]['id']}]
        diagnosis.add_junit(self.out, one)
        self.assertEqual(len(one[0]['assertion']), 1600)

    def test_normalizes_whitespace_without_allowing_secrets_or_mentions(self):
        for content in ('判断\n\t 空行。', '  判断   空行。 '):
            with patch.dict(self.finding, cause=content):
                self.assertEqual(diagnosis.validate(self.response, [{'id': self.key}])[0]['cause'], '判断 空行。')
        for content in ('name\n@user', 'password =\tprivate', 'bad\u200btext', 'https://example.invalid'):
            with patch.dict(self.finding, cause=content), self.assertRaisesRegex(ValueError, 'unsafe_text'):
                diagnosis.validate(self.response, [{'id': self.key}])

    @staticmethod
    def envelope(value, finish='stop'):
        text = value if isinstance(value, str) else json.dumps(value)
        raw = {'choices': [{'message': {'content': text}, 'finish_reason': finish}],
               'usage': {'total_tokens': 142, 'private': 'do-not-copy'}}
        response = io.BytesIO(json.dumps(raw).encode())
        response.status = 200
        return response

    @staticmethod
    def http(code, delay='1'):
        return urllib.error.HTTPError('https://example.invalid', code, 'do-not-copy',
                                      {'Retry-After': delay}, io.BytesIO(b'do-not-copy'))

    def test_transient_or_invalid_first_attempt_recovers_once(self):
        for error, phase, code, hint in [
                (self.http(429, '2'), 'request', 'http_429', ''),
                (self.http(503), 'request', 'http_503', ''),
                (TimeoutError(), 'request', 'timeout', ''),
                (urllib.error.URLError('do-not-copy'), 'request', 'connection', ''),
                (io.BytesIO(b'{}'), 'parse', 'invalid_envelope', '结构'),
                (self.envelope('{"findings":'), 'parse', 'invalid_json', '缩短'),
                (self.envelope('{}', 'length'), 'parse', 'truncated', '缩短'),
                (self.envelope({'findings': [{**self.finding, 'cases':[2]}]}), 'validate', 'case_range', '编号'),
                (self.envelope({'findings': [{**self.finding, 'category':'前置冲突'}]}), 'validate', 'category', '前提冲突'),
                (self.envelope({'findings': [self.finding]*2}), 'validate', 'duplicate_case', '编号'),
                (self.envelope({'findings': [{**self.finding, 'note':'do-not-copy'}]}), 'validate', 'finding_fields', '结构'),
                (self.envelope({'findings': [{**self.finding, 'cause':'x'*201}]}), 'validate', 'field_length', '缩短')]:
            with (self.subTest(code=code), patch.object(urllib.request, 'build_opener') as make,
                  patch.object(diagnosis.time, 'sleep') as wait):
                calls = make.return_value.open
                calls.side_effect = [error, self.envelope(self.response)]
                result = self.diagnose()
                self.assertEqual(result['status'], 'ready')
                self.assertEqual(result['model_calls'], calls.call_count)
                first, last = result['attempts']
                self.assertEqual((first['stage'], first['code']), (phase, code))
                self.assertEqual(last['code'], 'ok')
                self.assertEqual(last['http_status'], 200)
                self.assertEqual(last['finish_reason'], 'stop')
                if code == 'truncated':
                    self.assertEqual(first['finish_reason'], 'length')
                    self.assertEqual(first['usage']['total_tokens'], 142)
                self.assertEqual(result['usage'], {'total_tokens':142})
                first_request, second_request = (json.loads(call.args[0].data)['messages'] for call in calls.call_args_list)
                self.assertEqual(first_request[1], second_request[1])
                self.assertNotIn('do-not-copy', json.dumps([second_request, result]))
                self.assertNotIn(self.llm['api_key'], json.dumps(result))
                if phase == 'request':
                    wait.assert_called_once_with(2 if code == 'http_429' else 1)
                    self.assertEqual(first_request[0], second_request[0])
                else:
                    wait.assert_not_called()
                    self.assertIn(hint, second_request[0]['content'][len(diagnosis.SYSTEM):])

    def test_unsafe_permanent_and_excessive_wait_fail_without_retry(self):
        for fault, code in [(self.http(401), 'http_401'), (self.http(403), 'http_403'),
                            (urllib.error.URLError(ssl.SSLCertVerificationError()), 'certificate'),
                            (ssl.SSLCertVerificationError(), 'certificate'),
                            (self.http(429, '90'), 'http_429'),
                            (self.envelope({}, 'content_filter'), 'content_filter'),
                            (self.envelope({'findings': [{**self.finding, 'fix':'@name do-not-copy'}]}), 'unsafe_text')]:
            with (self.subTest(code=code), patch.object(urllib.request, 'build_opener') as make,
                  patch.object(diagnosis.time, 'sleep') as wait):
                make.return_value.open.side_effect = [fault]
                result = self.diagnose()
                self.assertEqual(result['status'], 'unavailable')
                self.assertEqual(result['attempts'][0]['code'], code)
                self.assertNotIn('do-not-copy', json.dumps(result))
                self.assertEqual(make.return_value.open.call_count, 1)
                wait.assert_not_called()
                if code == 'http_429':
                    self.assertEqual(result['retry_skipped'], 'budget')

    def test_retry_does_not_restart_the_clock(self):
        with (patch.object(urllib.request, 'build_opener') as make,
              patch.object(diagnosis.time, 'monotonic', side_effect=[0, 0, 0, 30, 30, 32, 32, 33]),
              patch.object(diagnosis.time, 'sleep') as wait):
            calls = make.return_value.open
            calls.side_effect = [self.http(429, '2'), self.envelope(self.response)]
            result = self.diagnose()
        self.assertEqual(result['status'], 'ready')
        wait.assert_called_once_with(2)
        self.assertEqual([c.kwargs['timeout'] for c in calls.call_args_list], [30, 13])

    def test_two_parse_failures_keep_evidence_and_no_third_call(self):
        with patch.object(urllib.request, 'build_opener') as make:
            make.return_value.open.side_effect = [self.envelope('do-not-copy'), self.envelope('invalid')]
            result = self.diagnose()
            self.assertEqual(make.return_value.open.call_count, 2)
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual([a['code'] for a in result['attempts']], ['invalid_json']*2)
        self.analysis['diagnosis'] = result
        write_analysis(self.out, self.analysis)
        with ZipFile(self.out/'failure-analysis.zip') as z:
            data = z.read('failure-analysis.json')
            self.assertNotIn(b'do-not-copy', data)
            self.assertEqual(json.loads(data)['diagnosis'], result)
        comment = official_comment(self.analysis, '1.2.5', 2)
        self.assertIn('9/10', comment)
        self.assertIn('解析失败', comment)
        self.assertIn('failure-analysis.zip', comment)

    def test_interrupted_evaluation_retries_advice_only(self):
        with patch.object(urllib.request, 'build_opener') as make:
            make.return_value.open.side_effect = [self.envelope('invalid'), self.envelope({'advice':'稍后\n重试同一提交。'})]
            result = diagnosis.recovery('评测', 'error', 'timeout', self.llm)
        self.assertEqual(result['model_calls'], 2)
        self.assertEqual(result['advice'], '稍后 重试同一提交。')
