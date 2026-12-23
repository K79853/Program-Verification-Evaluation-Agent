import hashlib
import io
import json
import struct
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from verification import candidate, delivery, elf, issue, submission
from verification.failure_analysis import make_analysis, official_comment
from verification.official import check_identity, direct_command
from test_submission import tar_bytes

TASK = 'miserlou__loop.209927c'
HEAD, BASE = '1' * 40, '2' * 40
SCRIPT = b'#!/usr/bin/env python3\nprint("example")\n'
DIGEST = hashlib.sha256(SCRIPT).hexdigest()
PR = dict(source_event='pull_request_comment', comment=dict(body='@evaluate-agent 对这个代码提交进行下测试'),
          pull_request=dict(number=3), issue=dict(number=3))


def fixture_elf(kind=2, machine=62, entry=0x400078):
    header = struct.pack('<16sHHIQQQIHHHHHH', b'\x7fELF\x02\x01\x01', kind, machine, 1,
                         entry, 64, 0, 0, 64, 56, 1, 0, 0, 0)
    segment = struct.pack('<II6Q', 1, 5, 0, 0x400000, 0, 121, 121, 4096)
    return header + segment + b'\0'


def archive_elf(data, mode=0o755, kind=tarfile.REGTYPE, copies=1):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode='w:gz') as archive:
        archive.addfile(tarfile.TarInfo('head/compile.sh'))
        for _ in range(copies):
            info = tarfile.TarInfo('head/loop')
            info.mode, info.type = mode, kind
            info.size = len(data) if info.isfile() else 0
            archive.addfile(info, io.BytesIO(data))
    return raw.getvalue()


class CandidateTests(TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.out = Path(self.folder.name) / 'run-8'
        self.out.mkdir()
        self.base = tar_bytes({'import/src/main.rs': b'reference', 'import/Cargo.toml': b'[package]'})
        self.files = {'head/loop': SCRIPT, 'head/LICENSE.txt': b'license', 'head/tests/test_script.py': b'test',
                      'head/src/main.rs': b'reference', 'head/Cargo.toml': b'[package]',
                      'head/submission.tar.gz': b'untrusted archive'}
        self.changes = ['loop', 'tests/test_script.py']
        self.goal = '实现一个行为兼容的命令行程序'
        self.repo = Mock()
        self.repo.name = 'team/test'
        self.repo.is_directory.return_value = False
        self.repo.api.side_effect = self.api
        self.repo.source_archive.side_effect = lambda ref, **kw: self.base if ref == BASE else tar_bytes(self.files)
        self.repo.file.side_effect = lambda p, ref, **kw: SCRIPT if (p, ref) == ('loop', HEAD) else None
        index = {TASK: dict(commit=candidate.TREES[TASK]['commit'], sha256=candidate.fingerprint(self.base))}
        matcher = patch.dict(candidate.TREES, index, clear=True)
        matcher.start()
        self.addCleanup(matcher.stop)

    def api(self, url, **kwargs):
        if url == '/pulls/3':
            return dict(head=dict(repo=dict(full_name=self.repo.name), sha=HEAD), base=dict(sha=BASE),
                        state='open', body='处理 #2', title='CLI')
        if url == '/issues/2':
            return dict(number=2, title='CLI', body=self.goal)
        if url.startswith('/pulls/3/files?'):
            return [dict(filename=f) for f in self.changes]
        raise AssertionError(url)

    def plan(self, task=None):
        action, args = issue.issue_command(PR)
        self.assertEqual(action, 'evaluate')
        return issue.resolve_plan(action, dict(args, task=task), self.repo, 3, PR, self.out, 8)

    def model_files(self, files):
        self.changes = list(files)
        self.files.update({'head/' + path: content for path, content in files.items()})
        self.repo.file.side_effect = lambda p, ref, **kw: files.get(p) if ref == HEAD else None

    def model_plan(self):
        return issue.resolve_plan('evaluate', {}, self.repo, 3, PR, self.out, 8,
                                  llm=dict(base_url='https://example.invalid', api_key='not-in-plan', model='demo'))

    def test_no_model_when_rules_succeed_or_task_conflicts(self):
        with patch.object(delivery, 'model_json') as call:
            self.assertIn('script', self.model_plan())
            self.binary(fixture_elf())
            self.assertIn('binary', self.model_plan())
            self.goal += ' other__cli.1234567'
            with self.assertRaisesRegex(ValueError, '不一致'):
                self.model_plan()
            call.assert_not_called()

    def test_select_deep_script_and_keep_secrets_out_of_feedback(self):
        path = "deliveries/版本 2/show 'report'.py"
        self.model_files({path: SCRIPT, 'tests/probe.py': SCRIPT, '.env': b'TOKEN=secret',
                          'keys/secret.pem': b'private data', 'notes.md': b'ignore this file'})
        with patch.object(delivery, 'model_json', return_value=(
                dict(choice=1, mode='script'), dict(total_tokens=87))) as call:
            plan = self.model_plan()
        context = json.loads(call.call_args.args[2])
        self.assertEqual([i['path'] for i in context['files']], [path])
        self.assertEqual(context['issue']['body'], self.goal)
        self.assertNotIn('not-in-plan', json.dumps(plan))
        meta = submission.stage_repository(self.repo, plan, self.out, reuse_archive=True)
        self.assertEqual(meta['selection']['usage']['total_tokens'], 87)
        self.assertEqual(meta['script']['sha256'], DIGEST)
        with tarfile.open(self.out / submission.SUBMISSION) as archive:
            self.assertEqual(archive.extractfile(path).read(), SCRIPT)
            self.assertNotIn('src/main.rs', archive.getnames())

    def test_select_builder_with_spaces_pins_only_changed_sources(self):
        self.model_files({'tools/viewer/build it.sh': b'#!/bin/sh\ncc file.c -o executable\n',
                          'tools/viewer/file.c': b'int main(){}', 'other/program.c': b'other'})
        with patch.object(delivery, 'model_json', return_value=(dict(choice=1, mode='builder'), {})):
            plan = self.model_plan()
        meta = submission.stage_repository(self.repo, plan, self.out)
        self.assertEqual(meta['source_dir'], 'tools/viewer')
        with tarfile.open(self.out / submission.SUBMISSION) as archive:
            self.assertEqual(set(archive.getnames()), {'compile.sh', 'file.c', 'build it.sh'})
            self.assertIn(b"sh './build it.sh'", archive.extractfile('compile.sh').read())
        self.files['head/tools/viewer/file.c'] = b'changed'
        with self.assertRaisesRegex(ValueError, '固定提交'):
            submission.stage_repository(self.repo, plan, self.out)

    def test_select_nested_project_and_single_source(self):
        for name, content, kind in [('src/app.c', b'int main(){}', 'compile'),
                                     ('a/snippet.py', b'print(1)', 'interpreted'),
                                     ('build/ui/compile.sh', b'#!/bin/sh\ncc main.c -o executable', 'project')]:
            files = {name: content}
            if kind == 'project':
                files['build/ui/main.c'] = b'int main(){}'
            self.files = {}
            self.model_files(files)
            with patch.object(delivery, 'model_json', return_value=(dict(choice=1, mode=kind), {})):
                plan = self.model_plan()
            meta = submission.stage_repository(self.repo, plan, self.out)
            self.assertEqual(meta['build_recipe'], 'compile-script' if kind == 'project' else kind)

    def test_invalid_model_output_cannot_supply_a_path_command_or_mode(self):
        self.model_files({'out/cli.py': SCRIPT})
        for reply in (dict(choice=1, mode='script', command='ls'), dict(choice=1, mode='script', path='loop'),
                      dict(choice=True, mode='script'), dict(choice=0, mode='none'), dict(choice=2, mode='script'),
                      dict(choice=1, mode='elf'), dict(choice=1, mode='sh -c'), {}):
            with (patch.object(delivery, 'model_json', return_value=(reply, {})),
                  self.assertRaisesRegex(ValueError, '唯一')):
                self.model_plan()
        with (patch.object(delivery, 'model_json', side_effect=ValueError('hidden token')),
              self.assertRaisesRegex(ValueError, '^AI 未返回可用的入口选择。请核对模型连接后重试。$')):
            self.model_plan()

    def test_deleted_links_and_reference_copies_are_not_options(self):
        self.model_files({'release/entry.py': SCRIPT})
        self.base = tar_bytes({'import/reference.py': SCRIPT})
        candidate.TREES[TASK]['sha256'] = candidate.fingerprint(self.base)
        with patch.object(delivery, 'model_json') as model:
            with self.assertRaisesRegex(ValueError, '没有可验证'):
                self.model_plan()
            model.assert_not_called()
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            self.assertEqual(delivery.inventory(archive_elf(SCRIPT, kind=kind), {'loop', 'absent'}), ({}, []))

    def test_recheck_head_after_model_choice(self):
        self.model_files({'dist/my-app': SCRIPT})
        def answer(*args, **kw):
            self.repo.api.side_effect = lambda url: dict(state='open', head=dict(sha=BASE), base=dict(sha=BASE))
            return dict(choice=1, mode='script'), {}
        with (patch.object(delivery, 'model_json', side_effect=answer),
              self.assertRaisesRegex(ValueError, '提交已变化')):
            self.model_plan()

    def test_same_content_is_independent_of_import_prefix_and_order(self):
        alternate = tar_bytes({'other/Cargo.toml': b'[package]', 'other/src/main.rs': b'reference'})
        self.assertEqual(candidate.fingerprint(self.base), candidate.fingerprint(alternate))
        self.assertNotEqual(candidate.fingerprint(self.base), candidate.fingerprint(tar_bytes({'r/x': b'x'})))

    def test_implicit_and_explicit_select_only_changed_program(self):
        for requested in (None, TASK):
            plan = self.plan(requested)
            self.assertEqual((plan['task'], plan['linked_issue'], plan['commit']), (TASK, 2, HEAD))
            meta = submission.stage_repository(self.repo, plan, self.out, reuse_archive=True)
            self.assertEqual(meta['script'], {'path': 'loop', 'sha256': DIGEST})
            with tarfile.open(self.out / 'submission.tar.gz') as archive:
                self.assertEqual(set(archive.getnames()), {'loop', 'LICENSE.txt', 'compile.sh'})
                self.assertEqual(archive.extractfile('loop').read(), SCRIPT)
                build = archive.extractfile('compile.sh').read()
                self.assertNotIn(b'cargo', build)
                self.assertIn(DIGEST.encode(), build)

    def test_mismatched_candidate_archive_is_rejected(self):
        self.files['head/loop'] = SCRIPT + b'extra'
        with self.assertRaisesRegex(ValueError, '固定提交'):
            submission.stage_repository(self.repo, self.plan(), self.out)

    def binary(self, data):
        self.repo.file.side_effect = lambda path, ref, **kw: data if (path, ref) == ('loop', HEAD) else None
        self.repo.source_archive.side_effect = lambda ref, **kw: self.base if ref == BASE else archive_elf(data)

    def test_elf_direct_is_separate_from_source_build(self):
        for kind in (2, 3):
            data = fixture_elf(kind)
            self.binary(data)
            plan = self.plan()
            self.assertEqual(plan['binary']['sha256'], hashlib.sha256(data).hexdigest())
            meta = submission.stage_repository(self.repo, plan, self.out, reuse_archive=True)
            self.assertEqual(meta['build_recipe'], 'direct-elf')
            self.assertFalse((self.out / submission.SUBMISSION).exists())
            with tarfile.open(self.out / elf.ARCHIVE) as staged:
                self.assertEqual(staged.getnames(), [elf.PAYLOAD])
                self.assertEqual(staged.extractfile(elf.PAYLOAD).read(), data)
            self.assertIn(meta['binary']['sha256'], direct_command(meta['binary']))
            with self.assertRaisesRegex(ValueError, 'prebuilt ELF'):
                submission.stage_source(archive_elf(data), self.out)
            with self.assertRaisesRegex(ValueError, '/pack'):
                issue.resolve_plan('pack', {}, self.repo, 3, PR, self.out, 8)

    def test_bad_or_ambiguous_elf_rejected(self):
        for data in (fixture_elf()[:64], fixture_elf()[:-1], fixture_elf(machine=183),
                     fixture_elf(kind=1), fixture_elf(entry=0), fixture_elf(entry=0x401000)):
            self.binary(data)
            with self.assertRaisesRegex(ValueError, 'ELF'):
                self.plan()
        self.binary(fixture_elf())
        self.changes.append('other')
        with self.assertRaisesRegex(ValueError, '唯一'):
            self.plan()
        with self.assertRaises(ValueError):
            direct_command({'sha256': 'invalid'})

    def test_only_original_regular_elf_is_staged(self):
        data = fixture_elf()
        self.binary(data)
        binary = self.plan()['binary']
        for archive in (archive_elf(data, mode=0o644), archive_elf(data, copies=2),
                        archive_elf(data, kind=tarfile.SYMTYPE), archive_elf(data, kind=tarfile.LNKTYPE),
                        archive_elf(data + b'changed'), tar_bytes({'repo/other': data})):
            with self.assertRaises(ValueError):
                elf.stage(archive, binary, self.out)

    def test_solution_precedes_binary(self):
        self.binary(fixture_elf())
        self.repo.is_directory.return_value = True
        self.changes.extend(['solution/compile.sh', 'solution/main.c'])
        plan = self.plan()
        self.assertEqual(plan['source_dir'], 'solution')
        self.assertNotIn('binary', plan)

    def test_direct_report_checks_bytes_and_discloses_no_build(self):
        binary = elf.describe('loop', fixture_elf())
        for actual in (binary['sha256'], None, 'f'*64):
            summary = dict(source=dict(binary=binary), status='scored', task=TASK,
                           test_revision='b'*40, built_executable_sha256=actual, passed=1, total=1)
            check_identity(summary)
            analysis = make_analysis(summary, 'team/test', 3, HEAD)
            text = official_comment(analysis, '1.2.5', 3)
            self.assertIn('未验证源码构建', text)
            self.assertNotIn(binary['sha256'], text)
            self.assertEqual(analysis['binary'], binary)
            if actual == binary['sha256']:
                self.assertIn('1/1', text)
            else:
                self.assertIn('未计分', text)
                self.assertNotIn('1/1', text)

    def test_regular_feature_pr_on_same_base_stays_project(self):
        self.goal = '增加发布版本检查工具'
        self.changes = ['scripts/check_version.py', 'tests/test_version.py']
        self.assertEqual(self.plan()['action'], 'project')

    def test_changed_base_does_not_match_by_name(self):
        self.base = tar_bytes({'root/loop': b'not the imported project'})
        self.assertIsNone(self.plan()['task'])

    def test_multiple_entries_and_unchanged_code_are_rejected(self):
        self.changes.append('loop.py')
        with self.assertRaisesRegex(ValueError, '唯一'):
            self.plan()
        self.changes = ['tests/test_loop.py']
        with self.assertRaisesRegex(ValueError, '唯一'):
            self.plan()
        self.changes = ['loop']
        self.repo.file.side_effect = lambda p, *_a, **kw: SCRIPT if p == 'loop' else None
        with self.assertRaisesRegex(ValueError, '未变化'):
            self.plan()

    def test_reject_wrong_task_and_conflicting_issue(self):
        with self.assertRaisesRegex(ValueError, '不一致'):
            self.plan('other__cli.1234567')
        self.goal += ' ProgramBench other__cli.1234567'
        with self.assertRaisesRegex(ValueError, '不一致'):
            self.plan()

    def test_official_result_requires_same_executable_bytes(self):
        for digest in (DIGEST, 'a' * 64, None):
            summary = dict(source={'script': {'path': 'loop', 'sha256': DIGEST}}, status='scored', task=TASK,
                           test_revision='b'*40, built_executable_sha256=digest, passed=1, total=1)
            check_identity(summary)
            analysis = make_analysis(summary, 'team/test', 3, HEAD)
            comment = official_comment(analysis, '1.2.5', 3)
            if digest == DIGEST:
                self.assertEqual(analysis['executable_sha256'], DIGEST)
                self.assertNotIn(DIGEST, comment)
                self.assertIn('1/1', comment)
            else:
                self.assertEqual(summary['status'], 'incomplete')
                self.assertNotIn('1/1', comment)
                self.assertIn('未计分', comment)
