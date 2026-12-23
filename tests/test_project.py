from contextlib import contextmanager
import io
import json
from pathlib import Path
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from verification import intent, issue, project, runtime

SHA = 'a' * 40
NAME = 'team/repository'
LLM = dict(api_key='unused', model='stub', base_url='https://example.invalid')
BODY = dict(source_event='pull_request_comment', issue={'number': 5}, pull_request={'number': 5})
PROBE = dict(file='tools/check.py', args=[], exit=1, contains=['mismatch', 'value'])
PLAN = dict(action='project', commit=SHA, pull_request=5, task=None)


def request(text):
    return dict(BODY, comment={'id': 8, 'body': '@evaluate-agent ' + text})


def repository():
    repo = Mock()
    repo.name = NAME
    repo.file.return_value = None
    repo.is_directory.return_value = False
    def api(url, **kw):
        if url == '/pulls/5':
            return dict(head=dict(repo=dict(full_name=NAME), sha=SHA), base=dict(sha='c'*40),
                        state='open', body='Fixes #7', title='Change')
        if url.startswith('/pulls/5/files?'):
            return [dict(filename='tools/check.py'), dict(filename='tests/test_tool.py')]
        if url == '/issues/7':
            return dict(number=7, body='Report a mismatch')
        raise AssertionError(url)
    repo.api.side_effect = api

    def source(commit, path):
        with tarfile.open(path, 'w:gz') as arc:
            for name in ('tools/check.py', 'tests/test_tool.py'):
                arc.addfile(tarfile.TarInfo(name), io.BytesIO())
        return dict(commit=commit)
    repo.prepare_source.side_effect = source
    return repo


class IntentTests(TestCase):
    def test_original_phrases_and_normalization(self):
        for phrase in ('对pr进行评测', '帮我·评测', '帮我 评测', '对当前 PR 进行评测', '复评当前代码'):
            self.assertEqual(issue.issue_command(request(phrase))[0], 'evaluate')

    def test_classifier_cannot_override_scope_or_args(self):
        with patch.object(intent, 'model_json', return_value=({'action': 'evaluate'}, {})) as model:
            self.assertEqual(issue.issue_command(request('替我核验变更'), llm=LLM)[0], 'evaluate')
            model.assert_called_once()
            model.return_value = ({'action': 'evaluate', 'commit': SHA}, {})
            with self.assertRaises(ValueError):
                issue.issue_command(request('替我核验变更'), llm=LLM)
            model.reset_mock()
            self.assertEqual(issue.issue_command(request('/evaluate --commit ' + SHA), llm=LLM)[1]['commit'], SHA)
            for msg in ('不要评测', '/undefined', '上次的结果在哪'):
                with self.assertRaises(ValueError):
                    issue.issue_command(request(msg), llm=LLM)
            with self.assertRaises(ValueError):
                issue.issue_command(dict(request('替我核验变更'),sender={'is_bot':True}), llm=LLM)
            model.assert_not_called()

    def test_unavailable_classifier(self):
        with patch.object(intent, 'model_json', side_effect=ValueError('token ABC')):
            self.assertEqual(issue.issue_command(request('对pr进行评测'), llm=LLM)[0], 'evaluate')
            with self.assertRaisesRegex(ValueError, '模型'):
                issue.issue_command(request('代我核验'), llm=LLM)

    def test_project_does_not_replace_official_or_history(self):
        repo = repository()
        from test_submission import tar_bytes
        repo.source_archive.return_value = tar_bytes({'project/README.md': b'ordinary repository'})
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'run-9'
            def plan(text):
                return issue.resolve_plan('evaluate', {}, repo, 5, request(text), path, 9)
            self.assertEqual(plan('/evaluate')['action'], 'project')
            with self.assertRaisesRegex(ValueError, 'ProgramBench'):
                plan('请运行官方评测')
            with patch.object(issue, 'resolve_source', return_value=dict(pull_request=5, commit=SHA, task='official')):
                self.assertEqual(plan('/evaluate')['action'], 'evaluate')
            prior = Path(tmp)/'run-8'
            prior.mkdir()
            (prior/'plan.json').write_text(json.dumps(dict(source_dir='old')))
            with patch.object(issue, 'latest_suite', return_value=prior):
                self.assertEqual(plan('/evaluate')['action'], 'replay')

    def test_diagnostic_for_unknown_command(self):
        with patch.object(runtime, 'execute') as execute:
            body = request('/ignored')
            report = runtime.handle(dict(event_id=8), body, (repository(), 2, 5, 'bot'))
            self.assertEqual('intent',report['stage'])
            for token in ['原因','未执行测试','/evaluate','识别指令']:
                self.assertIn(token,report['summary'])
            execute.assert_not_called()


class ProjectTests(TestCase):
    def test_test_selection(self):
        self.assertEqual(project.tests({'Cargo.toml': b'', 'tests/test_api.py':b''}, ['tests/test_api.py']),
                         [['python3','-m','unittest','discover','-s','tests','-p','test*.py','-v']])
        self.assertEqual(project.tests({'go.mod':b''}, ['main.go']), [['go','test','./...']])
        self.assertEqual(project.tests({'app_test.py': b'import pytest'}, ['app.py']), [['python3','-m','pytest','-q']])

    def test_model_is_never_a_shell(self):
        for edit in [dict(file='../tool.py'),dict(args=[';ls']),dict(exit=True),dict(contains=[]),
                     dict(file='/bin/bash'),dict(command='anything'),dict(file='unknown.py')]:
            with patch.object(project, 'model_json', return_value=({'probes':[dict(PROBE,**edit)]}, {})):
                probes, reason = project.acceptance(LLM, {'issue':{'number':4}}, ['tools/check.py'])
                self.assertEqual(probes, [])
                self.assertIn('模型',reason)

    def test_stale_pr(self):
        repo = repository()
        with self.assertRaisesRegex(ValueError, '变化'):
            project.context(repo,dict(PLAN,commit='f'*40))

    def test_real_exits_and_assertions_decide(self):
        for exit_code, output, expected in [(1,'value mismatch',2),(1,'wrong value',1),(0,'value mismatch',1)]:
            @contextmanager
            def run(mode, source, out):
                self.assertEqual(mode,'uml')
                def execute(cmd):
                    if cmd[1]=='-m':
                        return dict(exit=0,output='Ran 4 tests in 1.2s',truncated=False)
                    self.assertEqual(cmd, ['python3','./tools/check.py'])
                    return dict(exit=exit_code,output=output,truncated=False)
                yield execute
            with (TemporaryDirectory() as tmp, patch.object(project,'runner',run),
                  patch.object(project,'model_json',return_value=({'probes':[PROBE]}, {}))):
                summary=project.evaluate(repository(),PLAN,Path(tmp),LLM,'uml',lambda phase:None)
                self.assertEqual(summary['passed'],expected)
                self.assertEqual(summary['issue'],7)
                self.assertIn('工单 #7',project.comment(summary,PLAN))
                self.assertNotIn('官方评测全部通过',project.comment(summary,PLAN))

    def test_zero_tests_never_green(self):
        @contextmanager
        def empty(*args):
            yield lambda command: dict(exit=0,output='Ran 0 tests in 1s',truncated=False)
        with TemporaryDirectory() as tmp, patch.object(project,'runner',empty):
            with self.assertRaisesRegex(ValueError,'有效用例'):
                project.evaluate(repository(),PLAN,Path(tmp),{},'docker',lambda phase:None)

    def test_interrupted_runtime_shows_advice_without_a_label(self):
        advice = '等待服务恢复后重试原提交。'
        with (patch.dict(runtime.ACTIVE, phase='preparing_task_image', commit=SHA),
              patch.object(runtime.diagnosis, 'recovery', return_value={'advice': advice})):
            message = runtime.failure(TimeoutError(), llm=LLM)['summary']
        self.assertIn('未执行测试', message)
        self.assertIn('等待外部服务超时', message)
        self.assertNotIn('AI 建议', message)
        self.assertTrue(message.endswith('\n\n' + advice))

    def test_timeouts_do_not_leak_commands(self):
        with patch.dict(runtime.ACTIVE, phase='project_tests',commit=SHA):
            result=runtime.failure(subprocess.TimeoutExpired('Bearer key',180))
            self.assertIn(SHA,result['summary'])
            self.assertIn('180',result['summary'])
            self.assertNotIn('Bearer',result['summary'])
