"""Generate input cases, measure the reference, and replay sealed suites."""
import base64
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import urllib.error
import urllib.request

from .sandbox import probe_many
from .source import safe_path

SCHEMA = 1
REPOSITORY_RUNNER = 'repository-cli-v1'
MAX_REPOSITORY_CASES = 600
MAX_SUITE_BYTES = 6 * 1024 * 1024
MAX_BINARY_FIXTURE = 64 * 1024


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def bounded_text(value, limit):
    if not isinstance(value, str) or '\x00' in value or len(value.encode()) > limit:
        raise ValueError('Invalid or oversized text field.')
    return value


def input_bytes(value):
    return base64.b64decode(value['base64'], validate=True) if isinstance(value, dict) else value.encode()


def bounded_input(value, limit, binary):
    if binary and isinstance(value, dict) and set(value) == {'base64'}:
        encoded = bounded_text(value['base64'], ((limit + 2) // 3) * 4)
        if len(input_bytes(value)) > limit:
            raise ValueError('Binary input exceeds its size limit.')
        return {'base64': encoded}
    return bounded_text(value, limit)


def clean_case(case, *, binary_fixtures=False):
    allowed = {'name', 'category', 'argv', 'stdin', 'files'}
    if binary_fixtures:
        allowed.update(('steps', 'watch', 'terminal', 'stderr_normalizer', 'git_history', 'git_tag',
                        'loopback_http', 'file_event', 'stdout_normalizer', 'terminal_graphics',
                        'workspace_paths', 'environment', 'filesystem', 'http_server', 'fixed_epoch', 'git_layout',
                        'fixture_mtimes', 'tcp_exchange'))
    if not isinstance(case, dict) or set(case) - allowed:
        raise ValueError('Invalid input fields.')
    name = bounded_text(case['name'], 100)
    category = bounded_text(case['category'], 60)
    sequence = 'steps' in case
    if not name.strip() or not category.strip():
        raise ValueError('Expected a named case and category.')
    invocation = clean_invocation({'argv': case.get('argv', [] if sequence else None), 'stdin': case.get('stdin', '')},
                                  binary_fixtures)
    files = case.get('files', {})
    if not isinstance(files, dict) or len(files) > 4:
        raise ValueError('Too many fixtures.')
    fixtures = {safe_path(name).as_posix(): bounded_input(
                    value, MAX_BINARY_FIXTURE if isinstance(value, dict) else 8192, binary_fixtures)
                for name, value in files.items()}
    if len(files) != len(fixtures):
        raise ValueError('Duplicate fixture path.')
    result = {'name': name, 'category': category, **invocation, 'files': fixtures}
    if 'fixed_epoch' in case:
        if 'terminal' in case or type(case['fixed_epoch']) is not int or not 0 <= case['fixed_epoch'] <= 4102444800:
            raise ValueError('Invalid pipe-mode wall clock fixture.')
        result['fixed_epoch'] = case['fixed_epoch']
    if 'filesystem' in case:
        result['filesystem'] = clean_filesystem(case['filesystem'], fixtures)
    if 'fixture_mtimes' in case:
        times = case['fixture_mtimes']
        declared = fixtures.keys() | result.get('filesystem', {}).keys()
        if not isinstance(times, dict) or not times or not times.keys() <= declared or any(
                type(epoch) is not int or not 0 <= epoch <= 4102444800 for epoch in times.values()):
            raise ValueError('Fixture timestamps require declared files and bounded Unix times.')
        result['fixture_mtimes'] = times
    if 'environment' in case:
        environments = case['environment']
        supported = {'LS_COLORS', 'ENTR_RESTART_SIGNAL', 'ENTR_STATUS_SCRIPT', 'EV_TRACE', 'GOMAXPROCS', 'TMPDIR',
                     'EDITOR', 'PAGER', 'GENERATE_MANPAGE', 'RIPGREP_CONFIG_PATH', 'XDG_CONFIG_HOME',
                     'TERM', 'COLORTERM', 'CLICOLOR_FORCE'}
        if not isinstance(environments, dict) or not environments or set(environments) - supported:
            raise ValueError('Unsupported fixture environment option.')
        checked = {name: bounded_text(value, 1024) for name, value in environments.items()}
        if 'GOMAXPROCS' in checked and checked['GOMAXPROCS'] not in ('1', '2'):
            raise ValueError('A fixture can use at most two Go runtime workers.')
        if 'TMPDIR' in checked and checked['TMPDIR'] != '.':
            raise ValueError('Temporary files must stay in the local fixture directory.')
        if 'EV_TRACE' in checked and checked['EV_TRACE'] != '1':
            raise ValueError('Invalid file event tracing configuration.')
        if checked.get('TERM', 'dumb') not in ('dumb', 'xterm', 'xterm-256color', 'linux'):
            raise ValueError('Unsupported terminal capability profile.')
        if checked.get('COLORTERM', 'truecolor') not in ('truecolor', '24bit'):
            raise ValueError('Unsupported terminal color profile.')
        if checked.get('CLICOLOR_FORCE', '1') != '1':
            raise ValueError('Forced terminal color must be enabled with CLICOLOR_FORCE=1.')
        if any(checked.get(program, 'true') not in ('cat', 'echo', 'true', 'false') for program in ('EDITOR', 'PAGER')):
            raise ValueError('Editor and pager fixtures use a fixed local program.')
        result['environment'] = checked
    if sequence:
        if invocation['argv'] or invocation['stdin'] or not isinstance(case['steps'], list) or not 1 <= len(case['steps']) <= 3:
            raise ValueError('Expected 1–3 separate workflow steps.')
        result.update(steps=[clean_invocation(step, True) for step in case['steps']],
                      watch=clean_watch(case.get('watch', {})))
    elif 'watch' in case:
        if 'terminal' not in case:
            raise ValueError('File observation requires workflow steps or a terminal scenario.')
        result['watch'] = clean_watch(case['watch'])
    if 'terminal' in case:
        if sequence or invocation['stdin']:
            raise ValueError('Terminal actions supply the input for a single invocation.')
        terminal = clean_terminal(case['terminal'])
        if 'stdin_file' in terminal and terminal['stdin_file'] not in fixtures:
            raise ValueError('Terminal standard input must name a declared local fixture.')
        if output := terminal.get('stdout_file'):
            if (result.get('watch', {}).get(output) not in ('content', 'paths')
                    or output in fixtures or output in result.get('filesystem', {})):
                raise ValueError('Redirected terminal output needs a new watched file.')
        result['terminal'] = terminal
    if 'stderr_normalizer' in case:
        if case['stderr_normalizer'] not in ('diagnostic_timestamp', 'go_log_timestamp', 'rust_panic_pid'):
            raise ValueError('Invalid stderr normalization.')
        result['stderr_normalizer'] = case['stderr_normalizer']
    if 'git_history' in case:
        history = case['git_history']
        if (not isinstance(history, list) or not 2 <= len(history) <= 6
                or any(not isinstance(msg, str) or len(msg) > 120 or not msg.strip()
                       or '\0' in msg or '\n' in msg for msg in history)
                or any(path.partition('/')[0] == '.git' for path in fixtures.keys() | result.get('filesystem', {}).keys())):
            raise ValueError('Invalid synthetic Git history.')
        result['git_history'] = history
    if 'git_tag' in case:
        tag = bounded_text(case['git_tag'], 48)
        if 'git_history' not in result or not re.fullmatch(r'[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*', tag):
            raise ValueError('Invalid synthetic release tag.')
        result['git_tag'] = tag
    if 'git_layout' in case:
        layout = case['git_layout']
        reserved = ('ve-origin.git',) if layout in ('local_remote', 'diverged_remote') else ('ve-history.txt', 've-topic.txt')
        if layout == 'changes':
            reserved = ('ve-history.txt', 've-staged.txt')
        elif layout in ('branch_graph', 'branch_aliases'):
            reserved = ('ve-history.txt', 've-topic.txt', 've-review.txt')
        elif layout == 'published_branches':
            reserved = ('ve-history.txt', 've-origin.git')
        elif layout == 'interleaved_merges':
            reserved = ('ve-history.txt', 've-hotfix.txt', 've-release-one.txt', 've-release-two.txt')
        elif layout == 'dirty_branch_graph':
            reserved = ('ve-history.txt', 've-hotfix.txt', 've-release-one.txt', 've-release-two.txt', 've-staged.txt')
        elif layout == 'wide_commit':
            reserved = ('ve-history.txt', 've-many')
        if ('git_history' not in result
                or layout not in ('branches', 'merge', 'local_remote', 'changes', 'branch_graph',
                                  'published_branches', 'diverged_remote', 'interleaved_merges',
                                  'dirty_branch_graph', 'wide_commit', 'branch_aliases')
                or any(path.partition('/')[0] in reserved
                       for path in fixtures.keys() | result.get('filesystem', {}).keys())):
            raise ValueError('Invalid local Git graph fixture.')
        result['git_layout'] = layout
    if 'loopback_http' in case:
        http = case['loopback_http']
        route_path = r'(?:/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,39}){1,5}'
        valid = http is True or (isinstance(http, dict) and set(http) in ({'fixture'}, {'fixture', 'path'}) and
                                 isinstance(http['fixture'], str) and http['fixture'] in fixtures and
                                 isinstance(path := http.get('path', '/fixture'), str) and
                                 re.fullmatch(route_path, path))
        if isinstance(http, dict) and set(http) == {'routes'}:
            routes = http['routes']
            valid = isinstance(routes, dict) and 1 <= len(routes) <= 4 and all(
                isinstance(route, str) and re.fullmatch(route_path, route) and
                isinstance(source, str) and source in fixtures for route, source in routes.items())
        if not valid or any(name in case for name in ('terminal', 'file_event')):
            raise ValueError('Invalid loopback fixture.')
        result['loopback_http'] = http
    if 'http_server' in case:
        requests = case['http_server']
        if (sequence or invocation['stdin'] or any(key in case for key in (
                'terminal', 'terminal_graphics', 'file_event', 'loopback_http')) or
                not isinstance(requests, list) or not 1 <= len(requests) <= 4):
            raise ValueError('Invalid private HTTP server scenario.')
        for request in requests:
            if (not isinstance(request, dict) or set(request) - {
                    'path', 'method', 'range', 'upload', 'observe', 'upload_hash', 'depth', 'archive',
                    'basic_auth', 'mkdir', 'body_digest', 'normalize_etag'}
                    or request.get('method') not in ('GET', 'HEAD', 'POST', 'PROPFIND', 'OPTIONS')
                    or not isinstance(path := request.get('path'), str) or len(path) > 160
                    or not re.fullmatch(r'/[A-Za-z0-9_./-]*(?:\?[A-Za-z0-9_=/.-]+(?:&[A-Za-z0-9_=/.-]+)*)?', path)
                    or any(part in ('.', '..') for part in path.partition('?')[0].split('/'))
                    or path.startswith('//')):
                raise ValueError('HTTP server observations need ordinary local paths.')
            if request['method'] == 'POST':
                source = request.get('upload')
                if ('range' in request or len(request.keys() & {'mkdir', 'upload'}) != 1
                        or not re.fullmatch(r'/upload\?path=/(?:[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*)?', path)):
                    raise ValueError('A local form needs one upload or directory field and an ordinary upload path.')
                if 'upload' in request and (
                        not isinstance(source, str) or source not in fixtures
                        or len(input_bytes(fixtures[source])) > 8192
                        or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,59}', source.rsplit('/', 1)[-1])):
                    raise ValueError('A file upload needs one declared fixture with a simple filename.')
                if 'mkdir' in request and (not isinstance(request['mkdir'], str)
                                           or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,31}', request['mkdir'])):
                    raise ValueError('A local directory form needs one simple directory name.')
            elif 'upload' in request or 'mkdir' in request:
                raise ValueError('A local form needs a POST request.')
            if 'basic_auth' in request and (not isinstance(request['basic_auth'], str)
                                            or not re.fullmatch(r'[A-Za-z0-9_.-]{1,32}:[A-Za-z0-9_.-]{1,64}',
                                                                request['basic_auth'])):
                raise ValueError('Basic authentication needs a bounded local fixture user and password.')
            if 'upload_hash' in request:
                checksum = request['upload_hash']
                if ('upload' not in request or not isinstance(checksum, dict)
                        or set(checksum) != {'algorithm', 'matches'}
                        or checksum['algorithm'] not in ('sha256', 'sha512') or type(checksum['matches']) is not bool):
                    raise ValueError('An upload checksum needs a supported algorithm and a comparison result.')
            if request['method'] == 'PROPFIND':
                if request.get('depth') not in ('0', '1'):
                    raise ValueError('A WebDAV depth is limited to the resource or one child level.')
                if 'normalize_etag' in request and request['normalize_etag'] is not True:
                    raise ValueError('Invalid WebDAV ETag normalization.')
            elif 'depth' in request or 'normalize_etag' in request:
                raise ValueError('WebDAV depth and ETag observations need a PROPFIND request.')
            if 'archive' in request and (request['method'] != 'GET' or 'range' in request
                                         or request['archive'] not in ('tar', 'tar_gz', 'zip')):
                raise ValueError('Archive observations need a supported complete GET response.')
            if 'body_digest' in request and (request['body_digest'] is not True or request['method'] != 'GET'
                                             or 'archive' in request):
                raise ValueError('A body digest needs a GET response without an archive projection.')
            if 'range' in request and (not isinstance(request['range'], str)
                                       or not re.fullmatch(r'bytes=(?:[0-9]{1,8}-[0-9]{0,8}|-[0-9]{1,8})',
                                                           request['range'])):
                raise ValueError('Expected one ordinary HTTP byte range.')
            if 'observe' in request and (not isinstance(request['observe'], list) or not 1 <= len(request['observe']) <= 4
                                        or any(header not in ('Accept-Ranges', 'Cache-Control', 'Content-Disposition',
                                                              'Content-Encoding', 'Content-Range', 'Last-Modified',
                                                              'WWW-Authenticate', 'X-Fixture-Label')
                                               for header in request['observe'])):
                raise ValueError('Unsupported HTTP response header observation.')
        result['http_server'] = requests
    if 'tcp_exchange' in case:
        exchange = case['tcp_exchange']
        incompatible = ('steps','terminal','terminal_graphics','file_event','loopback_http','http_server')
        required = {'peer_argv', 'control_port', 'messages'}
        alternatives = {'peer_exits', 'observe_peer_disconnect', 'observe_listener_disconnect', 'without_echo'}
        if (any(key in case for key in incompatible) or invocation['stdin'] or not invocation['argv']
                or not isinstance(exchange, dict) or not required <= exchange.keys()
                or set(exchange) - required - alternatives
                or type(exchange['control_port']) is not int or not 1024 <= exchange['control_port'] <= 65535
                or exchange['control_port'] in (18090,18091)):
            raise ValueError('Invalid isolated TCP exchange scenario.')
        peer = clean_invocation({'argv':exchange['peer_argv']}, binary_fixtures)['argv']
        messages = exchange['messages']
        selected = alternatives & exchange.keys()
        if len(selected) > 1 or any(exchange[key] is not True for key in selected):
            raise ValueError('An isolated TCP exchange can select one additional observation.')
        if 'peer_exits' in exchange:
            if not peer or exchange['peer_exits'] is not True or messages != []:
                raise ValueError('A terminating local peer needs an invocation and an empty message list.')
        elif (not peer or not isinstance(messages, list) or not 1 <= len(messages) <= 3
                or any(not isinstance(body, str) or not re.fullmatch(r'[A-Za-z0-9 ,._-]{1,128}\n', body)
                       for body in messages)):
            raise ValueError('A TCP exchange needs a peer and short ordinary text messages.')
        result['tcp_exchange'] = {**exchange, 'peer_argv':peer}
    if 'stdout_normalizer' in case:
        if case['stdout_normalizer'] not in (
                'icmp_timing', 'http_benchmark', 'http_download', 'elapsed_footer', 'filesystem_ids'
        ) or 'terminal' in case:
            raise ValueError('Invalid stdout normalization.')
        result['stdout_normalizer'] = case['stdout_normalizer']
    if 'workspace_paths' in case:
        if case['workspace_paths'] is not True or any(
                name in case for name in ('terminal', 'terminal_graphics', 'file_event')):
            raise ValueError('Invalid workspace path normalization.')
        result['workspace_paths'] = True
    if 'file_event' in case:
        event = case['file_event']
        if (any(name in case for name in ('terminal', 'steps')) or not isinstance(event, dict)
                or not isinstance(event.get('path'), str)):
            raise ValueError('Invalid local file event.')
        path = safe_path(event['path'])
        if set(event) == {'path', 'replacement'} and path.as_posix() in fixtures:
            result['file_event'] = {'path': path.as_posix(), 'replacement': bounded_text(event['replacement'], 1024)}
        elif (set(event) == {'path', 'operation', 'replacement'} and event['operation'] == 'replace'
              and path.as_posix() in fixtures):
            result['file_event'] = {'path': path.as_posix(), 'operation': 'replace',
                                    'replacement': bounded_text(event['replacement'], 1024)}
        elif set(event) == {'path', 'operation'} and (
                event['operation'] in ('remove', 'chmod') and path.as_posix() in fixtures or
                event['operation'] == 'create' and path.as_posix() not in fixtures and any(
                    path.parent in safe_path(name).parents for name in fixtures)):
            result['file_event'] = {'path': path.as_posix(), 'operation': event['operation']}
        else:
            raise ValueError('The file event must refer to a fixture or to a new file in its directory.')
    if 'terminal_graphics' in case:
        graphics = case['terminal_graphics']
        protocols = ('iterm2', 'kitty', 'sixel', 'vt240')
        if any(name in case for name in ('steps', 'terminal', 'file_event')):
            raise ValueError('Invalid terminal graphics fixture.')
        if isinstance(graphics, str) and graphics in protocols:
            result['terminal_graphics'] = graphics
        elif (isinstance(graphics, dict) and set(graphics) <= {'protocol', 'first_image', 'term', 'rows', 'cols'}
              and graphics.get('protocol') in protocols
              and type(graphics.get('first_image', False)) is bool
              and (not graphics.get('first_image') or graphics['protocol'] == 'iterm2')
              and graphics.get('term', 'xterm-256color') in ('xterm-256color', 'screen', 'unset', 'unknown')):
            if 'rows' in graphics or 'cols' in graphics:
                terminal_size(graphics.get('rows', 8), graphics.get('cols', 40))
            result['terminal_graphics'] = graphics
        else:
            raise ValueError('Invalid terminal graphics options.')
    return result


def clean_watch(watch):
    if (not isinstance(watch, dict) or len(watch) > 6
            or any(value not in ('presence', 'content', 'paths', 'mode', 'lines') for value in watch.values())):
        raise ValueError('Invalid file observation.')
    paths = {safe_path(path).as_posix(): value for path, value in watch.items()}
    if len(paths) != len(watch):
        raise ValueError('Duplicate observation path.')
    return paths


def clean_filesystem(entries, files):
    if not isinstance(entries, dict) or not 1 <= len(entries) <= 4:
        raise ValueError('Expected up to four local filesystem fixtures.')
    paths = set(map(safe_path, files))
    result = {}
    for name, entry in entries.items():
        path = safe_path(name)
        if path in paths or path.as_posix() in result or not isinstance(entry, dict):
            raise ValueError('Conflicting filesystem fixture.')
        kind = entry.get('kind')
        if (kind == 'symlink' and {'kind', 'target'} <= entry.keys()
                and set(entry) <= {'kind', 'target', 'absolute'}
                and ('absolute' not in entry or entry['absolute'] is True)):
            value = {'kind': kind, 'target': safe_path(bounded_text(entry['target'], 300)).as_posix()}
            if 'absolute' in entry:
                value['absolute'] = True
        elif kind == 'hardlink' and set(entry) == {'kind', 'target'}:
            target = safe_path(bounded_text(entry['target'], 300))
            if target not in paths:
                raise ValueError('A hardlink must target a declared regular file.')
            value = {'kind': kind, 'target': target.as_posix()}
        elif (kind == 'sparse' and set(entry) == {'kind', 'size'} and type(entry['size']) is int
              and 0 <= entry['size'] <= 2 * 1024 ** 4):
            value = dict(entry)
        elif (kind == 'directory' and set(entry) <= {
                'kind', 'world_writable', 'readable', 'numbered_files', 'sticky', 'setgid'}
              and type(entry.get('world_writable', False)) is bool and type(entry.get('readable', True)) is bool
              and type(entry.get('sticky', False)) is bool and type(entry.get('setgid', False)) is bool
              and (not entry.get('world_writable') or entry.get('readable', True))
              and type(entry.get('numbered_files', 0)) is int and 0 <= entry.get('numbered_files', 0) <= 512):
            value = dict(entry)
        else:
            raise ValueError('Invalid filesystem fixture.')
        result[path.as_posix()] = value
    declared = paths | set(map(safe_path, result))
    generated = {safe_path(name) / f'file-{index:03d}.txt' for name, entry in result.items()
                 for index in range(1, entry.get('numbered_files', 0) + 1)}
    if declared & generated:
        raise ValueError('A numbered filesystem fixture conflicts with a declared path.')
    leaves = paths | generated | {safe_path(name) for name, entry in result.items() if entry['kind'] != 'directory'}
    if any(parent in leaves for path in declared for parent in path.parents):
        raise ValueError('A filesystem fixture needs an ordinary parent directory.')
    return result


def clean_invocation(step, binary):
    if not isinstance(step, dict) or set(step) - {'argv', 'stdin', 'stdin_mode', 'stdout', 'interrupt_ms',
                                                  'timeout_seconds', 'address_space_mib'}:
        raise ValueError('Invalid invocation fields.')
    argv = step.get('argv')
    if not isinstance(argv, list) or len(argv) > 16:
        raise ValueError('Invalid argv list.')
    invocation = {'argv': [bounded_text(arg, 800) for arg in argv],
                  'stdin': bounded_input(step.get('stdin', ''), 8192, binary)}
    if 'address_space_mib' in step:
        memory = step['address_space_mib']
        if not binary or type(memory) is not int or not 32 <= memory <= 512:
            raise ValueError('Invalid local address space limit.')
        invocation['address_space_mib'] = memory
    if 'stdout' in step:
        if not binary or step['stdout'] not in ('closed_pipe', 'full_device'):
            raise ValueError('Invalid stdout mode.')
        invocation['stdout'] = step['stdout']
    if 'stdin_mode' in step:
        if (not binary or step['stdin_mode'] not in ('terminal', 'file')
                or step['stdin_mode'] == 'terminal' and input_bytes(invocation['stdin'])):
            raise ValueError('Expected file stdin or an empty terminal input.')
        invocation['stdin_mode'] = step['stdin_mode']
    for field, lower, upper in (('interrupt_ms', 100, 2000), ('timeout_seconds', 5, 28)):
        if field in step:
            value = step[field]
            if not binary or type(value) is not int or not lower <= value <= upper:
                raise ValueError(f'Invalid bounded invocation setting {field}.')
            invocation[field] = value
    return invocation


def terminal_size(rows, cols):
    if type(rows) is not int or type(cols) is not int or not 4 <= rows <= 64 or not 12 <= cols <= 160:
        raise ValueError('Invalid terminal dimensions.')
    return rows, cols


def clean_terminal(spec):
    if not isinstance(spec, dict) or set(spec) - {'rows', 'cols', 'actions', 'quit', 'settle_ms', 'epoch',
                                                   'projection', 'exit_signal', 'term', 'text', 'stdin_file',
                                                   'stdout_file', 'workspace_paths'}:
        raise ValueError('Invalid terminal scenario.')
    rows, cols = terminal_size(spec.get('rows', 24), spec.get('cols', 80))
    settle = spec.get('settle_ms', 180)
    projection = spec.get('projection', 'exact')
    if type(settle) is not int or not 100 <= settle <= 1200 or projection not in (
            'exact', 'shape', 'rates', 'changes', 'activity', 'text'):
        raise ValueError('Invalid terminal observation settings.')
    actions = spec.get('actions', [])
    if not isinstance(actions, list) or len(actions) > 8:
        raise ValueError('Expected at most eight terminal actions.')
    normalized = []
    for action in actions:
        if isinstance(action, str) and action:
            normalized.append(bounded_text(action, 16))
        elif isinstance(action, dict) and set(action) == {'rows', 'cols'}:
            height, width = terminal_size(action['rows'], action['cols'])
            normalized.append({'rows': height, 'cols': width})
        elif (isinstance(action, dict) and set(action) == {'wait_ms'}
              and type(action['wait_ms']) is int and 100 <= action['wait_ms'] <= 2600):
            normalized.append({'wait_ms': action['wait_ms']})
        elif isinstance(action, dict) and set(action) == {'signal'} and action['signal'] in ('INT', 'TERM', 'QUIT'):
            normalized.append({'signal': action['signal']})
        else:
            raise ValueError('Expected a key sequence, resize, process signal or bounded terminal wait.')
    quit_keys = bounded_text(spec.get('quit', '\x03'), 8)
    if not quit_keys:
        raise ValueError('A terminal scenario must specify how to exit.')
    result = {'rows': rows, 'cols': cols, 'actions': normalized, 'quit': quit_keys,
              'settle_ms': settle, 'projection': projection}
    if 'workspace_paths' in spec:
        if spec['workspace_paths'] is not True:
            raise ValueError('Invalid terminal workspace normalization.')
        result['workspace_paths'] = True
    if 'stdin_file' in spec:
        result['stdin_file'] = safe_path(bounded_text(spec['stdin_file'], 300)).as_posix()
    if 'stdout_file' in spec:
        output = bounded_text(spec['stdout_file'], 64)
        if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]*', output):
            raise ValueError('Invalid terminal output filename.')
        result['stdout_file'] = output
    if 'epoch' in spec:
        epoch = spec['epoch']
        if type(epoch) is not int or not 0 <= epoch <= 4102444800:
            raise ValueError('Invalid fixed wall clock.')
        result['epoch'] = epoch
    if 'exit_signal' in spec:
        if spec['exit_signal'] not in ('TERM', 'INT', 'QUIT'):
            raise ValueError('Invalid terminal exit signal.')
        result['exit_signal'] = spec['exit_signal']
    if 'term' in spec:
        if spec['term'] not in ('xterm-256color', 'linux', 'xterm', 'vt100'):
            raise ValueError('Invalid terminal type.')
        result['term'] = spec['term']
    if projection == 'text':
        text = spec.get('text')
        if isinstance(text, list):
            if not 1 <= len(text) <= 8:
                raise ValueError('Expected between one and eight terminal observation strings.')
            marks = [bounded_text(item, 64) for item in text]
            if len(set(marks)) != len(marks) or any(not mark.strip() for mark in marks):
                raise ValueError('Terminal observation strings must be visible and distinct.')
            result['text'] = marks
        elif not (mark := bounded_text(text, 64)).strip():
            raise ValueError('Terminal text observation needs a visible string.')
        else:
            result['text'] = mark
    elif 'text' in spec:
        raise ValueError('Terminal text needs the text projection.')
    return result


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def model_json(llm, system, prompt, max_tokens=5500):
    if not all(llm.get(k) for k in ('api_key', 'base_url', 'model')):
        raise ValueError('Configure a model in this repository’s AI API settings before /generate.')
    payload = {'model': llm['model'], 'response_format': {'type': 'json_object'},
        'max_tokens': max_tokens, 'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': prompt}]}
    if llm['model'].startswith('deepseek-'):
        payload['thinking'] = {'type': 'disabled'}
    body = json.dumps(payload).encode()
    request = urllib.request.Request(llm['base_url'].rstrip('/') + '/chat/completions', data=body,
        headers={'Authorization': 'Bearer ' + llm['api_key'], 'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=90) as response:
            raw = json.loads(response.read(512 * 1024))
        obj = json.loads(raw['choices'][0]['message']['content'])
    except urllib.error.HTTPError as error:
        raise ValueError(f'Model request returned HTTP {error.code}.') from None
    except (urllib.error.URLError, TimeoutError, KeyError, IndexError, TypeError, json.JSONDecodeError):
        raise ValueError('Model did not return a usable JSON case list.') from None
    if not isinstance(obj, dict):
        raise ValueError('Expected a model response object.')
    return obj, {k: raw.get('usage', {}).get(k) for k in ('prompt_tokens', 'completion_tokens', 'total_tokens')}


def trivial_outputs(case):
    if 'watch' in case:
        fixtures = case['files']
        initial = {}
        for name, observation in case['watch'].items():
            if name not in fixtures:
                initial[name] = 'missing'
            elif observation == 'presence':
                initial[name] = 'file'
            elif observation == 'mode':
                initial[name] = 'mode:0644'
            else:
                data = input_bytes(fixtures[name])
                initial[name] = (f'lines:{len(data.splitlines())}' if observation == 'lines'
                                 else 'sha256:' + hashlib.sha256(data).hexdigest())
        if 'steps' in case:
            baselines = ('empty_success', 'empty_failure', 'echo_stdin')
            return {kind: {'steps': [{**trivial_outputs(step)[kind], 'files': initial} for step in case['steps']]}
                    for kind in baselines}
    echoed = '' if 'stdout' in case else base64.b64encode(input_bytes(case['stdin'])).decode()
    baseline = {
        'empty_success': {'exit': 0, 'stdout': '', 'stderr': ''},
        'empty_failure': {'exit': 1, 'stdout': '', 'stderr': ''},
        'echo_stdin': {'exit': 0, 'stdout': echoed, 'stderr': ''},
    }
    if 'watch' in case:
        for value in baseline.values():
            value['files'] = initial
    return baseline


def validate_observation(value, watch=None):
    fields = {'exit', 'stdout', 'stderr'}
    if watch is not None:
        fields.add('files')
    if not isinstance(value, dict) or set(value) != fields or type(value['exit']) is not int or not 0 <= value['exit'] <= 255:
        raise ValueError('Invalid case observation.')
    for key in ('stdout', 'stderr'):
        if len(base64.b64decode(value[key], validate=True)) >= 65536:
            raise ValueError('Oversized expected output.')
    if watch is not None:
        states = value['files']
        if not isinstance(states, dict) or set(states) != set(watch):
            raise ValueError('Expected a state for each watched file.')
        for name, state in states.items():
            states_for_path = {'missing', 'directory', 'other'}
            if watch[name] == 'presence':
                states_for_path.add('file')
            observation = watch[name]
            pattern = {'content':r'sha256:[0-9a-f]{64}', 'paths':r'sha256:[0-9a-f]{64}',
                       'mode':r'mode:[0-7]{4}', 'lines':r'lines:[0-9]{1,7}'}.get(observation)
            if not isinstance(state, str) or (state not in states_for_path and (not pattern or not re.fullmatch(pattern, state))):
                raise ValueError('Invalid expected file state.')


def read_suite(data):
    if len(data) > MAX_SUITE_BYTES:
        raise ValueError('Suite size exceeds 6 MiB.')
    suite = json.loads(data)
    if not isinstance(suite, dict):
        raise ValueError('Expected a suite object.')
    content = {k: v for k, v in suite.items() if k != 'suite_id'}
    if (suite.get('schema_version') != SCHEMA or suite.get('kind') != 'generated_cli'
            or suite.get('runner') != REPOSITORY_RUNNER or not isinstance(suite.get('reference'), dict)
            or not isinstance(suite.get('cases'), list) or not 0 < len(suite['cases']) <= MAX_REPOSITORY_CASES
            or suite.get('suite_id') != hashlib.sha256(canonical(content)).hexdigest()):
        raise ValueError('Generated suite schema or fingerprint mismatch.')
    ids = set()
    for item in suite['cases']:
        case = clean_case(item['input'], binary_fixtures=True)
        if not re.fullmatch('[0-9a-f]{16}', item['id']) or item['id'] in ids:
            raise ValueError('Invalid or repeated case ID.')
        ids.add(item['id'])
        value = item['expected']
        if 'steps' in case:
            if (not isinstance(value, dict) or set(value) != {'steps'} or not isinstance(value['steps'], list)
                    or len(value['steps']) != len(case['steps'])):
                raise ValueError('Expected one observation per workflow step.')
            for step in value['steps']:
                validate_observation(step, case['watch'])
        else:
            validate_observation(value, case.get('watch'))
    return suite


def replay(suite, image, executable, out, candidate):
    rows = []
    families = {}
    observations = (row['observed'] for row in probe_many(image, executable, [item['input'] for item in suite['cases']]))
    for item, actual in zip(suite['cases'], observations, strict=True):
        expected = item['expected']
        status = 'passed' if actual == expected else ('error' if 'error' in actual else 'failed')
        rows.append({'id': item['id'], 'name': item['input']['name'], 'category': item['input']['category'],
                     'status': status, 'actual': actual,
                     'different_fields': [k for k, v in expected.items() if actual.get(k) != v]})
        provenance = item.get('provenance')
        if isinstance(provenance, dict) and provenance.get('semantic_facet'):
            family = provenance.get('input_family')
            if isinstance(family, str):
                families.setdefault(family, Counter())[status] += 1
    counts = Counter(row['status'] for row in rows)
    summary = {'kind': 'generated_cli_replay', 'status': 'incomplete' if counts['error'] else 'scored',
        'passed': counts['passed'], 'total': len(rows), 'counts': dict(counts), 'suite_id': suite['suite_id'],
        'candidate': candidate, 'model_calls': 0, 'cases': rows}
    summary['behavior_families'] = {name: {'passed': hits['passed'], 'total': sum(hits.values())}
                                    for name, hits in sorted(families.items())}
    out.mkdir(parents=True, exist_ok=True)
    temporary = out / 'summary.tmp'
    temporary.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(out / 'summary.json')
    lines = ['# 自生成套件复测', '', f"{counts['passed']}/{len(rows)} 通过，{counts['error']} 个运行错误。",
             f"套件 `{suite['suite_id']}`。", '']
    for name, scores in summary['behavior_families'].items():
        lines.append(f"- {name} 通过 {scores['passed']}/{scores['total']}。")
    lines.extend(['', '每项实际输出与字段差异见 `summary.json`。', ''])
    (out / 'report.md').write_text('\n'.join(lines))
    return summary
