import base64
import gzip
import hashlib
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from verification.probe_worker import (TERMINAL_LAUNCH, file_state, http_archive_contents,
                                       normalize_diagnostics, normalize_filesystem_ids, normalize_icmp,
                                       normalize_webdav_creation, normalize_workspace_paths,
                                       terminal_frame, terminal_number)
from verification.repository_boundaries import digit_and_text_boundaries
from verification.repository_formats import delimited_inputs, json_examples, json_inputs, timestamp_boundaries
from verification.repository_generation import (attach_long_operands, case_key, listed_subcommands, observation_key,
                                                options_from, positional_choices)
from verification.repository_toolchain import discover_module, module_build
from verification.sandbox import probe_many
from verification.suites import clean_case, trivial_outputs, validate_observation


class RepositoryModesTests(unittest.TestCase):
    def test_terminal_frame_tracks_the_presence_of_each_visible_marker(self):
        case = clean_case({'name': 'Find local files', 'category': 'Terminal', 'argv': [],
                           'terminal': {'projection': 'text', 'text': ['Found', 'Missing']}},
                          binary_fixtures=True)
        markers = case['terminal']['text']
        self.assertEqual(terminal_frame(b'\x1b[1mFound a match\x1b[0m\n', 'text', markers), [True, False])
        self.assertEqual(terminal_frame(b'No results\n', 'text', markers), [False, False])
        self.assertIsNone(terminal_frame(b' \n', 'text', markers))

    def test_terminal_deduplication_keeps_distinct_text_assertions(self):
        observation = {'exit': 0, 'stdout': base64.b64encode(b'{"frames":[false,true]}').decode(), 'stderr': ''}
        lower = {'terminal': {'projection': 'text', 'text': '43% acc'}}
        upper = {'terminal': {'projection': 'text', 'text': '67% acc'}}
        self.assertNotEqual(observation_key(lower, observation), observation_key(upper, observation))
        self.assertEqual(observation_key(lower, observation), observation_key({**lower, 'argv': ['-a']}, observation))

    def test_probe_retries_timed_out_batches_in_order(self):
        cases = [{'name': str(index)} for index in range(4)]

        def execute(*args, input, timeout):
            batch = json.loads(input)['cases']
            if len(batch) > 2:
                raise subprocess.TimeoutExpired('docker', timeout)
            return json.dumps([{'observed': row} for row in batch])

        with patch('verification.sandbox.docker', side_effect=execute) as run, \
                patch('verification.sandbox.cleanup'):
            self.assertEqual(probe_many('builder', '/executable', cases),
                             [{'observed': row} for row in cases])
        self.assertEqual(run.call_count, 3)

    def test_watched_line_count_distinguishes_appending_a_record(self):
        case = clean_case({'name': 'Append a record', 'category': 'Local history', 'argv': [],
                           'steps': [{'argv': ['log.csv']}], 'files': {'log.csv': 'header\nfirst\n'},
                           'watch': {'log.csv': 'lines'}}, binary_fixtures=True)
        baseline = trivial_outputs(case)['empty_success']['steps'][0]
        self.assertEqual(baseline['files'], {'log.csv': 'lines:2'})
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / 'log.csv').write_bytes(b'header\r\nfirst\r\nsecond\r\n')
            observed = file_state(workspace, 'log.csv', 'lines')
        self.assertEqual(observed, 'lines:3')
        validate_observation({**baseline, 'files': {'log.csv': observed}}, case['watch'])

    def test_discovers_locked_offline_builds(self):
        sources = {'go.mod': 'module example.org/tool\n', 'cmd/tool/main.go': 'package main\n'}
        go = discover_module(sources, sources.__getitem__)
        self.assertEqual(go['package'], './cmd/tool')
        self.assertIn('go build -cover -covermode=count', module_build(go, True))
        sources = {'Cargo.toml': '[package]\nname="tool"\n', 'Cargo.lock': '', 'src/main.rs': ''}
        rust = discover_module(sources, sources.__getitem__)
        self.assertIn('--locked --offline --release --bin tool', module_build(rust, False))
        self.assertIn('instrument-coverage', module_build(rust, True))
        sources['Cargo.toml'] += '\n[[bin]]\nname="renamed"\npath="src/main.rs"\n'
        self.assertEqual(discover_module(sources, sources.__getitem__)['target'], 'renamed')

    def test_documented_fractional_operands_and_unicode_spacing(self):
        options = options_from({'README': 'tool -H 0.6 file.txt'}, '  -H <SCALE>  Layout width', [])
        self.assertEqual(options['-H'][0], ('0.6',))
        cases = digit_and_text_boundaries(options)
        self.assertTrue(any(case.get('argv') == ['-H', '0.5'] for case in cases))
        self.assertTrue(any('\u2003' in case['steps'][1]['stdin'] for case in cases if 'steps' in case))

    def test_manpage_nested_numeric_choices_win_over_file_mentions(self):
        docs = {'tool.1': '.SH OPTIONS\n.TP\n.BI -I level\n.RS\n.TP\n.BR 3 " Report .bin location"\n'
                          '.TP\n.BR 5 " Report .bin formats"\n.RE\n'}
        self.assertEqual(options_from(docs, '', ['assets/example.bin'])['-I'], [('3',), ('5',), ('invalid',)])

    def test_attach_documented_operands_preserves_positional_flags(self):
        case = {'steps': [{'argv': ['--width', '-3', '--mode', 'html', '--', '--width', '10']}]}
        result = attach_long_operands(case, {'--width', '--mode'})
        self.assertEqual(result['steps'][0]['argv'], ['--width=-3', '--mode=html', '--', '--width', '10'])

    def test_ping_normalization_preserves_echo_counts_and_sequence(self):
        text = 'seq=1 time=18µs\n2 transmitted => 2 received\nmin=15µs avg=18µs max=21µs stddev=3µs'
        value = {'stdout': base64.b64encode(text.encode()).decode(), 'exit': 0}
        seen = base64.b64decode(normalize_icmp(value)['stdout']).decode()
        self.assertIn('seq=1 time=<timing>', seen)
        self.assertIn('2 transmitted => 2 received', seen)
        self.assertIn('min=<timing> avg=<timing> max=<timing> stddev=<timing>', seen)

    def test_go_diagnostics_keep_error_prefix_path_and_source_location(self):
        raw = b'[IMAGE ERROR] 2026/11/30 12:03:04 open image.png: missing\n2026/11/30 12:03:04.123456 main.go:8: failed\n'
        value = {'exit': 1, 'stderr': base64.b64encode(raw).decode()}
        seen = base64.b64decode(normalize_diagnostics(value, 'go_log_timestamp')['stderr'])
        self.assertEqual(seen, b'[IMAGE ERROR] open image.png: missing\nmain.go:8: failed\n')

    def test_rust_panic_diagnostics_keep_the_thread_and_source_location(self):
        raw = b"thread 'worker' (340) panicked at src/main.rs:17:5:\ncould not parse model (line 9)\n"
        observed = {'exit': 101, 'stderr': base64.b64encode(raw).decode()}
        result = normalize_diagnostics(observed, 'rust_panic_pid')
        self.assertEqual(base64.b64decode(result['stderr']),
                         b"thread 'worker' panicked at src/main.rs:17:5:\ncould not parse model (line 9)\n")

    def test_workspace_output_keeps_the_case_filename_and_other_paths(self):
        value = {'exit': 1, 'stdout': '', 'stderr': base64.b64encode(
            b'/tmp/probe-example/data.json: /tmp/probe-other/data.json /tmp/probe-example-copy').decode()}
        seen = normalize_workspace_paths(value, Path('/tmp/probe-example'))
        self.assertEqual(base64.b64decode(seen['stderr']),
                         b'<workspace>/data.json: /tmp/probe-other/data.json /tmp/probe-example-copy')

    def test_filesystem_layout_rejects_links_leaving_the_case_root(self):
        sample = {'name': 'Directory stats', 'category': 'file metadata', 'argv': ['alias.txt'],
                  'files': {'sample.txt': 'synthetic fixture'},
                  'filesystem': {'alias.txt': {'kind': 'symlink', 'target': 'sample.txt'}}}
        accepted = clean_case(sample, binary_fixtures=True)
        self.assertEqual(accepted['filesystem']['alias.txt']['target'], 'sample.txt')
        with self.assertRaises(ValueError):
            clean_case({**sample, 'filesystem': {'alias.txt': {'kind': 'symlink', 'target': '../outside'}}},
                       binary_fixtures=True)

    def test_numbered_directory_fixture_rejects_colliding_declared_files(self):
        case = {'name': 'Dense listing', 'category': 'Terminal', 'argv': ['children'],
                'filesystem': {'children': {'kind': 'directory', 'numbered_files': 101}}}
        self.assertEqual(clean_case(case, binary_fixtures=True)['filesystem'], case['filesystem'])
        for name in ('children/file-001.txt', 'children/file-004.txt/nested'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                clean_case({**case, 'files': {name: 'competing contents'}}, binary_fixtures=True)

    def test_filesystem_ids_preserve_inode_equality_and_file_names(self):
        one = {'stdout': base64.b64encode(b'4   71 alias.txt\n4   71 original.txt\n4   85 separate.txt\n').decode()}
        two = {'stdout': base64.b64encode(b'54 102 alias.txt\n54 102 original.txt\n54 985 separate.txt\n').decode()}
        expected = (b'device-1 inode-1 alias.txt\ndevice-1 inode-1 original.txt\n'
                    b'device-1 inode-2 separate.txt\n')
        self.assertEqual(normalize_filesystem_ids(one), normalize_filesystem_ids(two))
        self.assertEqual(base64.b64decode(normalize_filesystem_ids(one)['stdout']), expected)

    def test_nested_time_boundary_keeps_every_other_field_fixed(self):
        value = {'time': '2020-01-01T00:00:00Z', 'next': {'time': '2020-01-02T00:00:00Z', 'version': '2'}}
        row, = timestamp_boundaries([value])
        self.assertEqual([json.loads(step['stdin'])['next']['time'] for step in row['steps']],
                         ['2019-12-31T23:59:59+00:00', '2020-01-01T00:00:00+00:00', '2020-01-01T00:00:01+00:00'])
        self.assertTrue(all(json.loads(step['stdin'])['next']['version'] == '2' for step in row['steps']))

    def test_one_local_file_change_applies_only_to_a_declared_fixture(self):
        case = {'name': 'watch a file', 'category': 'events', 'argv': ['input.txt'], 'files': {'input.txt': 'Original'},
                'file_event': {'path': 'input.txt', 'replacement': 'Updated'}}
        checked = clean_case(case, binary_fixtures=True)
        self.assertNotEqual(case_key(checked),
                            case_key(clean_case({**case, 'file_event': {'path': 'input.txt', 'replacement': 'Changed'}},
                                                binary_fixtures=True)))
        with self.assertRaises(ValueError):
            clean_case({**case, 'file_event': {'path': '../outside', 'replacement': 'Updated'}},
                       binary_fixtures=True)
        created = clean_case({**case, 'file_event': {'path': 'new.txt', 'operation': 'create'}},
                             binary_fixtures=True)
        self.assertNotEqual(case_key(checked), case_key(created))
        with self.assertRaises(ValueError):
            clean_case({**case, 'file_event': {'path': 'missing/new.txt', 'operation': 'create'}},
                       binary_fixtures=True)

    def test_http_service_case_records_only_bounded_local_requests(self):
        case = {'name': 'Serve a sample file', 'category': 'File server', 'argv': ['18089'],
                'files': {'sample.txt': 'fixture text\n'},
                'http_server': [{'method': 'GET', 'path': '/sample.txt'}]}
        checked = clean_case(case, binary_fixtures=True)
        head = {**case, 'http_server': [{'method': 'HEAD', 'path': '/sample.txt'}]}
        self.assertNotEqual(case_key(checked), case_key(clean_case(head, binary_fixtures=True)))
        for request in ({'method': 'POST', 'path': '/sample.txt'},
                        {'method': 'GET', 'path': '//example.invalid/sample.txt'},
                        {'method': 'GET', 'path': '/sample/../sample.txt'}):
            with self.assertRaises(ValueError):
                clean_case({**case, 'http_server': [request]}, binary_fixtures=True)
        upload = {'method':'POST','path':'/upload?path=/sample','upload':'sample.txt'}
        checked_upload = clean_case({**case, 'http_server': [upload]}, binary_fixtures=True)
        self.assertNotEqual(case_key(checked), case_key(checked_upload))
        upload['upload_hash'] = {'algorithm': 'sha256', 'matches': True}
        propfind = {'method': 'PROPFIND', 'path': '/sample', 'depth': '1'}
        archive = {'method': 'GET', 'path': '/sample?download=zip', 'archive': 'zip'}
        directory = {'method': 'POST', 'path': '/upload?path=/', 'mkdir': 'records'}
        archive['basic_auth'] = 'reader:local-example'
        requests = [upload, propfind, archive, directory]
        self.assertEqual(clean_case({**case, 'http_server': requests}, binary_fixtures=True)['http_server'], requests)
        for invalid in ({**propfind, 'depth': 'infinity'}, {**archive, 'range': 'bytes=0-4'},
                        {**upload, 'upload_hash': {'algorithm': 'sha1', 'matches': True}},
                        {**directory, 'mkdir': 'parent/child'}, {**archive, 'basic_auth': 'reader:local\nheader'}):
            with self.assertRaises(ValueError):
                clean_case({**case, 'http_server': [invalid]}, binary_fixtures=True)
        with self.assertRaises(ValueError):
            clean_case({**case, 'http_server': [{**upload, 'path':'/upload?path=/sample/..'}]},
                       binary_fixtures=True)
        partial = {'method':'GET','path':'/sample.txt','range':'bytes=2-5','observe':['Content-Range']}
        self.assertEqual(clean_case({**case,'http_server':[partial]},binary_fixtures=True)['http_server'],[partial])
        digest = {**partial, 'body_digest': True}
        self.assertEqual(clean_case({**case, 'http_server': [digest]}, binary_fixtures=True)['http_server'], [digest])
        exchange = {'name':'Local exchange','category':'TCP fixture','argv':['server'],
                    'tcp_exchange':{'control_port':7835,'peer_argv':['local'],'messages':['sample\n']}}
        self.assertEqual(clean_case(exchange,binary_fixtures=True)['tcp_exchange']['messages'],['sample\n'])
        early_exit = {**exchange['tcp_exchange'], 'peer_exits': True, 'messages': []}
        self.assertEqual(clean_case({**exchange, 'tcp_exchange': early_exit},
                                    binary_fixtures=True)['tcp_exchange'], early_exit)
        with self.assertRaises(ValueError):
            clean_case({**exchange,'tcp_exchange':{**exchange['tcp_exchange'],'control_port':18090}},
                       binary_fixtures=True)

    def test_http_archive_observations_compare_contents_instead_of_metadata(self):
        lesson = b'Test contents\n'
        expected = [{'path': 'notes/lesson.txt', 'kind': 'file', 'sha256': hashlib.sha256(lesson).hexdigest()}]
        plain_tar = BytesIO()
        with tarfile.open(fileobj=plain_tar, mode='w') as archive:
            member = tarfile.TarInfo('notes/lesson.txt')
            member.size = len(lesson)
            member.mtime = 42
            archive.addfile(member, BytesIO(lesson))
        zipped = BytesIO()
        with zipfile.ZipFile(zipped, mode='w') as archive:
            archive.writestr('notes/lesson.txt', lesson)
        for kind, payload in (('tar', plain_tar.getvalue()), ('tar_gz', gzip.compress(plain_tar.getvalue())),
                              ('zip', zipped.getvalue())):
            self.assertEqual(json.loads(http_archive_contents(payload, kind)), expected)

    def test_webdav_observation_preserves_modified_time_and_property_structure(self):
        response = (b'<D:creationdate>2026-11-30T12:05:00.1Z</D:creationdate>'
                    b'<D:getlastmodified>Wed, 01 Jan 2003 12:00:00 GMT</D:getlastmodified>')
        self.assertEqual(normalize_webdav_creation(response),
                         response.replace(b'2026-11-30T12:05:00.1Z', b'2000-01-01T00:00:00Z'))
        tags = {}
        self.assertEqual(normalize_webdav_creation(b'<D:getetag>2a-10-7f</D:getetag>', tags),
                         b'<D:getetag>inode-1-10-7f</D:getetag>')
        self.assertEqual(normalize_webdav_creation(
            b'<D:getetag>2a-10-8a</D:getetag><D:getetag>7b-2-1f</D:getetag>', tags),
            b'<D:getetag>inode-1-10-8a</D:getetag><D:getetag>inode-2-2-1f</D:getetag>')

    def test_terminal_case_can_record_files_after_the_process_exits(self):
        case = {'name': 'Rename a local file', 'category': 'File state', 'argv': [],
                'terminal': {'actions': ['r', 'next.txt'], 'quit': 'q'},
                'files': {'old.txt': 'sample'}, 'watch': {'old.txt': 'presence', 'next.txt': 'content'}}
        expected = clean_case(case, binary_fixtures=True)
        self.assertEqual(expected['watch'], case['watch'])
        changed = clean_case({**case, 'watch': {'old.txt': 'presence'}}, binary_fixtures=True)
        self.assertNotEqual(case_key(expected), case_key(changed))
        with self.assertRaises(ValueError):
            clean_case({**case, 'watch': {'../old.txt': 'presence'}}, binary_fixtures=True)
        capture = {**case, 'terminal': {**case['terminal'], 'stdout_file': 'selection.txt'},
                   'watch': {'selection.txt': 'content'}}
        self.assertEqual(clean_case(capture, binary_fixtures=True)['terminal']['stdout_file'], 'selection.txt')
        with self.assertRaises(ValueError):
            clean_case({**capture, 'watch': {}}, binary_fixtures=True)
        with self.assertRaises(ValueError):
            clean_case({**capture, 'terminal': {**capture['terminal'], 'stdout_file': '../outside'}},
                       binary_fixtures=True)
        timed = clean_case({**case, 'watch': {'old.txt': 'mode', 'next.txt': 'paths'},
                            'fixture_mtimes': {'old.txt': 946684800}}, binary_fixtures=True)
        self.assertEqual(timed['watch'], {'old.txt': 'mode', 'next.txt': 'paths'})
        self.assertNotEqual(case_key(timed), case_key(clean_case({**timed, 'fixture_mtimes': {'old.txt': 20}},
                                                                    binary_fixtures=True)))
        with self.assertRaises(ValueError):
            clean_case({**timed, 'fixture_mtimes': {'next.txt': 946684800}}, binary_fixtures=True)

    def test_multiline_help_and_structured_stdin_pairs(self):
        help_text = '  -direct\n      only direct entries\n  -style string\n      pass \'simple\' or \'compact\'\n'
        options = options_from({}, help_text, [])
        self.assertEqual(options['-direct'], [()])
        self.assertIn(('compact',), options['-style'])
        records = json_examples({'README.md': '```\n{"id":"one"}\n{"id":"two","flag":true}\n```'})
        self.assertEqual(len(records), 2)
        candidates = json_inputs(records, options, 0)
        paired = next(case for case in candidates if case['_provenance'].get('contrast'))
        one, two = paired['steps']
        self.assertEqual(one['stdin'], two['stdin'])
        self.assertNotEqual(one['argv'], two['argv'])

    def test_terminal_spec_affects_fingerprint_and_nonblank_projection(self):
        parent = {'name': 'demo', 'category': 'terminal', 'argv': [], 'terminal': {'quit': 'q', 'actions': ['s']}}
        first = clean_case(parent, binary_fixtures=True)
        second = clean_case({**parent, 'terminal': {'quit': 'q', 'actions': ['b']}}, binary_fixtures=True)
        self.assertNotEqual(case_key(first), case_key(second))
        self.assertEqual(terminal_frame(b'\x1b[32mabc\x1b[0m\n', 'shape'),
                         terminal_frame(b'\x1b[32mxyz\x1b[0m\n\n', 'shape'))
        self.assertNotEqual(terminal_frame(b'\x1b[32mabc\x1b[0m\n', 'shape'),
                            terminal_frame(b'\x1b[31mabc\x1b[0m\n', 'shape'))
        self.assertIsNone(terminal_frame(b'\x1b[32m  \x1b[0m\n\n', 'exact'))
        first_run = b'Lesson 1\nlast 76WPM   |'
        second_run = b'Lesson 1\nlast 335WPM  |'
        self.assertEqual(terminal_frame(first_run, 'rates'), terminal_frame(second_run, 'rates'))
        self.assertNotEqual(terminal_frame(first_run, 'rates'),
                            terminal_frame(second_run.replace(b'Lesson 1', b'Lesson 2'), 'rates'))

    def test_multiline_command_help_yields_positional_enum(self):
        root = 'Commands:\n  explain\n          Explain the output\n  help  Print this message\n\nOptions:\n'
        self.assertEqual(listed_subcommands(root), ['explain', 'help'])
        detail = 'Usage: tool explain <FORMAT>\n\nArguments:\n  <FORMAT>\n      [possible values: short, full]\n\nOptions:\n'
        self.assertEqual([case['argv'] for case in positional_choices(detail, ('explain',))],
                         [['explain', 'short'], ['explain', 'full'], ['explain', 'invalid']])

    def test_closed_stdout_is_a_per_step_observation(self):
        demo = {'name': 'Output consumer', 'category': 'stream', 'steps': [{'argv': [], 'stdin': 'test'}]}
        before = clean_case(demo, binary_fixtures=True)
        after = clean_case({**demo, 'steps': [{**demo['steps'][0], 'stdout': 'closed_pipe'}]}, binary_fixtures=True)
        self.assertNotEqual(case_key(before), case_key(after))
        with self.assertRaises(ValueError):
            clean_case({**demo, 'steps': [{'argv': [], 'stdout': 'file.txt'}]}, binary_fixtures=True)
        with self.assertRaises(ValueError):
            clean_case({**demo, 'steps': [{**demo['steps'][0], 'stdin_mode': 'terminal'}]}, binary_fixtures=True)
        terminal = clean_case({**demo, 'steps': [{'argv': [], 'stdin_mode': 'terminal'}]}, binary_fixtures=True)
        self.assertEqual(terminal['steps'][0]['stdin_mode'], 'terminal')

    def test_delimited_input_keeps_multiple_records_for_presentations(self):
        docs = {'README.md': 'Render CSV from stdin.'}
        examples = delimited_inputs(docs, '', {'--style': [('plain',), ('invalid',)], '--delimiter': [('x',)]})
        styled = [case for case in examples if '--style' in case['argv']]
        self.assertEqual([case['argv'] for case in styled], [['--style', 'plain']])
        self.assertIn('"with, separator",-2', styled[0]['stdin'])
        self.assertIn('label;value\n', next(case['stdin'] for case in examples if case['argv'] == ['--delimiter', ';']))

    def test_terminal_launcher_publishes_the_actual_child_exit_status(self):
        with tempfile.TemporaryDirectory() as directory:
            pid, status = Path(directory) / 'child.pid', Path(directory) / 'child.status'
            self.assertIsNone(terminal_number(status))
            subprocess.run([sys.executable, '-c', TERMINAL_LAUNCH, str(pid), str(status),
                            sys.executable, '-c', 'raise SystemExit(7)'], check=True, timeout=5)
            self.assertEqual(terminal_number(status), 7)
            self.assertGreater(terminal_number(pid), 1)
