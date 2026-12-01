"""This worker runs inside a disposable task container with no credentials or network."""
import base64
from contextlib import ExitStack, contextmanager
import errno
import fcntl
from functools import partial
import gzip
import hashlib
import http.client
from io import BytesIO
import json
import os
from pathlib import Path
import re
import resource
import select
import shlex
import shutil
import signal
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import termios
from threading import Thread
import time
import tty
import zipfile
import zlib


MAX_OBSERVED_FILE = 1024 * 1024


def limit_files(size, address_space_mib=None):
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))
    if address_space_mib is not None:
        memory = address_space_mib * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))


def process_file_limit(env):
    # The observation size is checked separately. Profiling writes its own files.
    if 'LLVM_PROFILE_FILE' in env or 'GOCOVERDIR' in env:
        return 16 * 1024 * 1024
    return MAX_OBSERVED_FILE


def stop_group(process, first_signal=signal.SIGKILL, *, grace=1):
    for sig in (first_signal, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=grace if sig == first_signal else 1)
            break
        except subprocess.TimeoutExpired:
            continue


def input_bytes(value):
    return base64.b64decode(value['base64'], validate=True) if isinstance(value, dict) else value.encode()


def invoke(executable, step, workspace, env):
    limit = process_file_limit(env)
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr, ExitStack() as descriptors:
        stdin = subprocess.PIPE
        stdin_mode = step.get('stdin_mode')
        if stdin_mode == 'terminal':
            master, stdin = os.openpty()
            descriptors.callback(os.close, master)
            descriptors.callback(os.close, stdin)
        elif stdin_mode == 'file':
            stdin = descriptors.enter_context(tempfile.TemporaryFile())
            stdin.write(input_bytes(step['stdin']))
            stdin.seek(0)
        write_end = None
        if step.get('stdout') == 'closed_pipe':
            read_end, write_end = os.pipe()
            os.close(read_end)
            descriptors.callback(os.close, write_end)
        elif step.get('stdout') == 'full_device':
            write_end = os.open('/dev/full', os.O_WRONLY)
            descriptors.callback(os.close, write_end)
        process = subprocess.Popen([executable, *step['argv']], cwd=workspace, env=env, stdin=stdin,
                                   stdout=stdout if write_end is None else write_end, stderr=stderr,
                                   start_new_session=True,
                                   preexec_fn=partial(limit_files, limit, step.get('address_space_mib')))
        payload = None if stdin_mode else input_bytes(step['stdin'])
        try:
            if 'interrupt_ms' in step:
                try:
                    process.communicate(payload, timeout=step['interrupt_ms'] / 1000)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGINT)
                    except ProcessLookupError:
                        pass
                    process.communicate(timeout=5)
            else:
                process.communicate(payload, timeout=step.get('timeout_seconds', 5))
        except subprocess.TimeoutExpired:
            stop_group(process)
            return {'error': 'timeout'}
        stdout.seek(0)
        stderr.seek(0)
        outs = [stdout.read(65536), stderr.read(65536)]
    if process.returncode < 0 or any(len(data) >= 65536 for data in outs):
        return {'error': 'signal_or_output_limit'}
    return {'exit': process.returncode, 'stdout': base64.b64encode(outs[0]).decode(),
            'stderr': base64.b64encode(outs[1]).decode()}


HTTP_FIXTURE = """
import base64
import gzip
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import sys
import time
from urllib.parse import urlsplit

routes = json.load(sys.stdin) if sys.argv[1:] == ['--routes'] else {}
fixture = base64.b64decode(sys.argv[1], validate=True) if len(sys.argv) > 1 and not routes else None
fixture_path = sys.argv[2] if len(sys.argv) > 2 else '/fixture'

class Handler(BaseHTTPRequestHandler):
    server_version = 'EvaluationFixture/1'
    sys_version = ''

    def date_time_string(self, timestamp=None):
        return 'Sat, 01 Jan 2000 12:00:00 GMT'

    def log_message(self, *args):
        pass

    def reply(self, body, content_type='application/json', encoding=None, code=None):
        if code is None:
            code = 404 if self.path == '/absent' else 302 if self.path == '/redirect' else 200
        self.send_response(code)
        if code == 302:
            self.send_header('Location', '/sample')
        if self.path == '/attachment':
            self.send_header('Content-Disposition', 'attachment; filename="sample.bin"')
        if encoding:
            self.send_header('Content-Encoding', encoding)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if self.path in routes:
            content_type = 'text/html; charset=utf-8' if self.path.endswith('.html') else 'application/octet-stream'
            self.reply(base64.b64decode(routes[self.path], validate=True), content_type)
        elif path == '/inspect':
            self.reply(json.dumps({'path': self.path, 'host': self.headers.get('Host'),
                                   'authenticated': 'Authorization' in self.headers},
                                  sort_keys=True).encode() + b'\\n')
        elif self.path == fixture_path and fixture is not None:
            content_type = 'text/html; charset=utf-8' if fixture_path.endswith('.html') else 'application/octet-stream'
            self.reply(fixture, content_type)
        elif self.path == '/image.png':
            image = bytes.fromhex('89504e470d0a1a0a0000000d49484452000000040000000308020000003b963991'
                                  '0000003249444154789c012700d8ff00559ee768b1fa7bc40d8ed7200080c91293d'
                                  'c25a6ef38b9024b00abf43dbe0750d11a63e42d7679461247e99ffbcd0000000049454e44ae426082')
            self.reply(image, 'image/png')
        elif self.path == '/nested':
            self.reply(b'{"label":"sample","nodes":[{"n":1,"ok":true},null],"empty":[]}\\n')
        elif self.path == '/quoted':
            self.reply(json.dumps({'label': 'a "quoted" note'}).encode() + b'\\n')
        elif self.path == '/minimal-headers':
            self.send_response_only(200)
            self.send_header('X-Sample', 'local metadata')
            self.end_headers()
        elif path.startswith('/status/') and path[8:] in (
                '200','201','202','204','302','304','400','403','404','408','410','429','500','502','503'):
            code = int(path[8:])
            body = b'' if code in (204,304) else HTTPStatus(code).phrase.encode()
            self.reply(body, 'text/plain', code=code)
        elif self.path == '/robots.txt':
            self.reply(b'User-agent: *\\nDisallow: /absent\\n', 'text/plain')
        elif self.path == '/sitemap.xml':
            self.reply(b'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                       b'<url><loc>http://127.0.0.1:18088/sample</loc></url></urlset>', 'application/xml')
        elif self.path == '/accept-check':
            if self.headers.get('Accept', '') == 'application/json':
                self.reply(b'{"accepted":true}\\n')
            else:
                self.send_error(406, 'This fixture expects application/json')
        elif self.path in ('/left.html', '/right.html'):
            self.reply(b'<html><a href="/shared-resource">Shared resource</a></html>', 'text/html')
        elif self.path == '/shared-resource':
            time.sleep(0.08)
            self.reply(b'{"resource":"shared"}\\n')
        elif self.path == '/compressed':
            self.reply(gzip.compress(b'{"label":"compressed fixture"}\\n', mtime=0), encoding='gzip')
        elif self.path == '/plain':
            self.reply(b'local text reply\\n', 'text/plain')
        elif self.path == '/stream.bin':
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(b'recorded streaming bytes\\0' * 32)
        elif self.path in ('/attachment', '/unnamed.bin'):
            self.reply(b'local binary fixture\\0\\x01\\x02', 'application/octet-stream')
        elif self.path == '/sample-paced.bin':
            chunks = [b'note 1\\n' * 32, b'note 2\\n' * 32, b'note 3\\n' * 32]
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Length', str(sum(map(len, chunks))))
            self.end_headers()
            if self.command != 'HEAD':
                for chunk in chunks:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    time.sleep(0.24)
        else:
            self.reply(b'{"label":"sample","count":2}\\n')

    do_HEAD = do_GET

    def request_body(self):
        if self.headers.get('Transfer-Encoding', '').lower() == 'chunked':
            chunks = bytearray()
            while len(chunks) < 4096:
                size = int(self.rfile.readline(32).split(b';', 1)[0], 16)
                if not size:
                    return bytes(chunks)
                if size < 0 or size > 4096 - len(chunks):
                    raise ValueError('Fixture request body is too large.')
                chunks.extend(self.rfile.read(size))
                self.rfile.read(2)
            return bytes(chunks)
        length = int(self.headers.get('Content-Length', '0'))
        return self.rfile.read(min(max(length, 0), 4096))

    def do_POST(self):
        self.connection.settimeout(1)
        try:
            body = self.request_body()
        except (ValueError, TimeoutError):
            self.send_error(400, 'Invalid fixture request')
            return
        kind = self.headers.get('Content-Type', '')
        payload = body.decode(errors='replace')
        if kind.startswith('multipart/form-data'):
            message = BytesParser(policy=policy.default).parsebytes(b'Content-Type: ' + kind.encode() + b'\\r\\n\\r\\n' + body)
            payload = {part.get_param('name', header='content-disposition'): part.get_payload(decode=True).decode(errors='replace')
                       for part in message.iter_parts() if part.get_param('name', header='content-disposition')}
        value = {'method': self.command, 'path': self.path, 'example': self.headers.get('X-Sample'),
                 'body': payload}
        self.reply(json.dumps(value, sort_keys=True).encode() + b'\\n')

    do_PUT = do_POST
    do_PATCH = do_POST
    do_DELETE = do_POST

server = HTTPServer(('127.0.0.1', 18088), Handler)
print('ready', flush=True)
server.serve_forever()
"""


@contextmanager
def loopback_fixture(enabled, files):
    if not enabled:
        yield True
        return
    command = [sys.executable, '-c', HTTP_FIXTURE]
    with ExitStack() as stack:
        input_file = subprocess.DEVNULL
        if isinstance(enabled, dict):
            if routes := enabled.get('routes'):
                encoded = {route: base64.b64encode(input_bytes(files[name])).decode() for route, name in routes.items()}
                input_file = stack.enter_context(tempfile.TemporaryFile())
                input_file.write(json.dumps(encoded).encode())
                input_file.seek(0)
                command.append('--routes')
            else:
                command.extend((base64.b64encode(input_bytes(files[enabled['fixture']])).decode(),
                                enabled.get('path', '/fixture')))
        with subprocess.Popen(command, stdin=input_file, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, start_new_session=True) as server:
            try:
                readable, _, _ = select.select([server.stdout], [], [], 3)
                yield bool(readable and server.stdout.readline() == b'ready\n')
            finally:
                stop_group(server, signal.SIGTERM)


def http_archive_contents(body, kind):
    limit = 65536
    entries = []
    if kind == 'zip':
        with zipfile.ZipFile(BytesIO(body)) as archive:
            members = archive.infolist()
            if len(members) > 64 or sum(member.file_size for member in members) > limit:
                raise ValueError('Archive observation limit exceeded.')
            for member in members:
                if member.is_dir():
                    entries.append({'path': member.filename.rstrip('/'), 'kind': 'directory'})
                else:
                    with archive.open(member) as source:
                        digest = hashlib.sha256(source.read(member.file_size + 1)).hexdigest()
                    entries.append({'path': member.filename, 'kind': 'file', 'sha256': digest})
    else:
        if kind == 'tar_gz':
            with gzip.GzipFile(fileobj=BytesIO(body)) as compressed:
                body = compressed.read(limit + 1)
        if len(body) > limit:
            raise ValueError('Archive observation limit exceeded.')
        with tarfile.open(fileobj=BytesIO(body), mode='r:') as archive:
            for member in archive:
                if len(entries) == 64 or member.size > limit:
                    raise ValueError('Archive observation limit exceeded.')
                entry = {'path': member.name, 'kind': 'other'}
                if member.isfile():
                    with archive.extractfile(member) as source:
                        entry.update(kind='file', sha256=hashlib.sha256(source.read(limit + 1)).hexdigest())
                elif member.isdir():
                    entry['kind'] = 'directory'
                elif member.issym() or member.islnk():
                    entry.update(kind='link', target=member.linkname)
                entries.append(entry)
    return json.dumps(sorted(entries, key=lambda entry: entry['path']), sort_keys=True).encode()


def normalize_webdav_creation(body, inodes=None):
    # Creation time follows the temporary filesystem clock, even with fixed fixture mtimes.
    body = re.sub(rb'<(?P<tag>(?:[a-zA-Z][\w.-]*:)?creationdate)>'
                  rb'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z</(?P=tag)>',
                  rb'<\g<tag>>2000-01-01T00:00:00Z</\g<tag>>', body)
    if inodes is None:
        return body

    def replace_inode(match):
        tag, inode, remainder = match.groups()
        index = inodes.setdefault(inode, len(inodes) + 1)
        return b'<' + tag + b'>inode-' + str(index).encode() + remainder + b'</' + tag + b'>'

    return re.sub(rb'<((?:[a-zA-Z][\w.-]*:)?getetag)>([0-9a-f]{1,16})'
                  rb'(-[0-9a-f]{1,16}(?:-[0-9a-f]{1,16})?)</\1>', replace_inode, body)


def invoke_http_server(executable, case, workspace, env):
    output = []
    inodes = {}
    with subprocess.Popen([executable, *case['argv']], cwd=workspace, env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          start_new_session=True) as server:
        try:
            deadline = time.monotonic() + 2.2
            for request in case['http_server']:
                headers = {'Connection': 'close'}
                body = None
                body_limit = MAX_OBSERVED_FILE if request.get('body_digest') else 16384
                if byte_range := request.get('range'):
                    headers['Range'] = byte_range
                if depth := request.get('depth'):
                    headers['Depth'] = depth
                if credentials := request.get('basic_auth'):
                    headers['Authorization'] = 'Basic ' + base64.b64encode(credentials.encode('ascii')).decode()
                if source := request.get('upload'):
                    name = source.rsplit('/', 1)[-1]
                    payload = input_bytes(case['files'][source])
                    if checksum := request.get('upload_hash'):
                        algorithm = checksum['algorithm']
                        digest_input = payload if checksum['matches'] else payload + b' different sample'
                        headers['X-File-Hash'] = hashlib.new(algorithm, digest_input).hexdigest()
                        headers['X-File-Hash-Function'] = algorithm.upper()
                    boundary = 'VEFixtureBoundaryB654F6'
                    headers['Content-Type'] = f'multipart/form-data; boundary={boundary}'
                    prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="path"; filename="{name}"\r\n'
                              'Content-Type: text/plain\r\n\r\n').encode()
                    body = prefix + payload + f'\r\n--{boundary}--\r\n'.encode()
                if directory := request.get('mkdir'):
                    boundary = 'VEFixtureBoundaryB654F6'
                    headers['Content-Type'] = f'multipart/form-data; boundary={boundary}'
                    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="mkdir"\r\n\r\n'
                            f'{directory}\r\n--{boundary}--\r\n').encode()
                while True:
                    conn = http.client.HTTPConnection('127.0.0.1', 18089, timeout=.6)
                    connected = False
                    try:
                        conn.connect()
                        connected = True
                        conn.request(request['method'], request['path'], body=body, headers=headers)
                        result = conn.getresponse()
                        received = result.read(body_limit + 1)
                    except (OSError, http.client.HTTPException):
                        if (output or (request['method'] == 'POST' and connected)
                                or server.poll() is not None or time.monotonic() >= deadline):
                            return {'error': 'http_server_response_unavailable'}
                        time.sleep(.04)
                    else:
                        break
                    finally:
                        conn.close()
                if len(received) > body_limit:
                    return {'error': 'http_server_observation_limit'}
                names = ('Content-Type', 'Content-Length', 'Location', 'Allow', *request.get('observe', ()))
                if 'archive' in request and 200 <= result.status < 300:
                    try:
                        received = http_archive_contents(received, request['archive'])
                    except (EOFError, OSError, RuntimeError, ValueError, tarfile.TarError, zipfile.BadZipFile, zlib.error):
                        return {'error': 'http_server_invalid_archive'}
                    names = tuple(name for name in names if name != 'Content-Length')
                if request['method'] == 'PROPFIND' and result.status == 207:
                    received = normalize_webdav_creation(received, inodes if request.get('normalize_etag') else None)
                    names = tuple(name for name in names if name != 'Content-Length')
                headers = {name: result.getheader(name) for name in
                           names}
                value = {'status': result.status, 'headers': headers}
                if request.get('body_digest'):
                    value['body_sha256'] = hashlib.sha256(received).hexdigest()
                else:
                    value['body'] = base64.b64encode(received).decode()
                output.append(value)
        finally:
            stop_group(server, signal.SIGTERM, grace=3)
    code = server.returncode
    observed = json.dumps(output, sort_keys=True).encode()
    if len(observed) >= 65536:
        return {'error': 'http_server_observation_limit'}
    return {'exit': 128 - code if code < 0 else code, 'stdout': base64.b64encode(observed).decode(), 'stderr': ''}


def invoke_tcp_exchange(executable, case, workspace, env):
    class Echo(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(.5)
            message = self.rfile.readline(130)
            if message.endswith(b'\n'):
                self.wfile.write(b'fixture: ' + message)

    class LocalServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    def connect(port, child):
        expires = time.monotonic() + 2.5
        while child.poll() is None and time.monotonic() < expires:
            try:
                return socket.create_connection(('127.0.0.1', port), timeout=.5)
            except ConnectionRefusedError:
                time.sleep(.05)
        raise TimeoutError

    options = {'cwd': workspace, 'env': env, 'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL,
               'stderr': subprocess.DEVNULL, 'start_new_session': True}
    spec = case['tcp_exchange']
    try:
        with ExitStack() as stack, ExitStack() as listener_cleanup, ExitStack() as peer_cleanup:
            if not spec.get('without_echo'):
                destination = stack.enter_context(LocalServer(('127.0.0.1',18090), Echo))
                background = Thread(target=destination.serve_forever, kwargs={'poll_interval':.05}, daemon=True)
                background.start()
                stack.callback(destination.shutdown)
            listener = subprocess.Popen([executable,*case['argv']], **options)
            listener_cleanup.callback(stop_group, listener, signal.SIGTERM)
            with connect(spec['control_port'], listener):
                pass
            if spec.get('peer_exits'):
                return invoke(executable, {'argv': spec['peer_argv'], 'stdin': ''}, workspace, env)
            peer = subprocess.Popen([executable,*spec['peer_argv']], **options)
            peer_cleanup.callback(stop_group, peer, signal.SIGTERM)
            replies = []
            for message in spec['messages']:
                with connect(18091, peer) as stream:
                    try:
                        stream.sendall(message.encode())
                        with stream.makefile('rb') as result:
                            reply = result.readline(150)
                    except ConnectionResetError:
                        if not spec.get('without_echo'):
                            raise
                        reply = b''
                    if not reply and spec.get('without_echo'):
                        reply = b'fixture connection closed without a reply\n'
                    replies.append(reply)
            if spec.get('observe_peer_disconnect'):
                peer_cleanup.close()
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    try:
                        with socket.create_connection(('127.0.0.1', 18091), timeout=.2):
                            pass
                    except ConnectionRefusedError:
                        replies.append(b'fixture tunnel closed\n')
                        break
                    time.sleep(.1)
                else:
                    replies.append(b'fixture tunnel still listening\n')
            if spec.get('observe_listener_disconnect'):
                listener_cleanup.close()
                try:
                    peer_exit = str(peer.wait(timeout=2)).encode()
                except subprocess.TimeoutExpired:
                    peer_exit = b'still running'
                replies.append(b'fixture peer exit after listener shutdown: ' + peer_exit + b'\n')
        return {'exit': 0, 'stdout': base64.b64encode(b''.join(replies)).decode(), 'stderr': ''}
    except (OSError, subprocess.SubprocessError):
        return {'error': 'local_tcp_exchange_unavailable'}


def invoke_file_event(executable, case, workspace, env):
    change = case['file_event']
    path = workspace / change['path']
    operation = change.get('operation')
    body = change.get('replacement', 'Local fixture\n').encode()
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen([executable, *case['argv']], cwd=workspace, env=env, stdin=subprocess.PIPE,
                                   stdout=stdout, stderr=stderr, start_new_session=True,
                                   preexec_fn=partial(limit_files, process_file_limit(env)))
        try:
            try:
                process.stdin.write(input_bytes(case['stdin']))
                process.stdin.close()
            except BrokenPipeError:
                pass
            deadline = time.monotonic() + 0.55
            while process.poll() is None and time.monotonic() < deadline:
                if os.fstat(stdout.fileno()).st_size:
                    break
                time.sleep(.025)
            if process.poll() is None:
                if not path.parent.resolve().is_relative_to(workspace):
                    return {'error': 'event_target_changed'}
                if operation == 'remove':
                    path.unlink()
                elif operation == 'chmod':
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    try:
                        os.fchmod(fd, 0o600)
                    finally:
                        os.close(fd)
                elif operation == 'replace':
                    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as incoming:
                        incoming.write(body)
                        substitute = Path(incoming.name)
                    substitute.replace(path)
                else:
                    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    flags |= os.O_CREAT | os.O_EXCL if operation == 'create' else os.O_TRUNC
                    with os.fdopen(os.open(path, flags, 0o600), 'wb') as destination:
                        destination.write(body)
                deadline = time.monotonic() + 1.1
                while process.poll() is None and time.monotonic() < deadline:
                    if operation is None and body in os.pread(stdout.fileno(), 65536, 0):
                        break
                    time.sleep(.025)
                if operation and process.poll() is None:
                    return {'error': 'file_event_exit_not_observed'}
            elif operation:
                return {'error': 'process_stopped_before_file_event'}
        except OSError:
            return {'error': 'event_target_changed'}
        finally:
            if process.poll() is None:
                stop_group(process, signal.SIGINT)
        out, err = (os.pread(stream.fileno(), 65536, 0) for stream in (stdout, stderr))
        if process.returncode is None or max(len(out), len(err)) >= 65536:
            return {'error': 'event_observation_limit'}
        code = process.returncode if process.returncode >= 0 else 128 - process.returncode
        return {'exit': code, 'stdout': base64.b64encode(out).decode(), 'stderr': base64.b64encode(err).decode()}


def invoke_graphics(executable, case, workspace, env):
    configuration = case['terminal_graphics']
    if isinstance(configuration, str):
        configuration = {'protocol': configuration}
    protocol = configuration['protocol']
    graphics_env = {**env, 'TERM': configuration.get('term', 'xterm-256color')}
    if graphics_env['TERM'] == 'unset':
        graphics_env.pop('TERM')
    if protocol == 'iterm2':
        graphics_env['TERM_PROGRAM'] = 'iTerm.app'
        replies = {b'\x1b]1337;ReportCellSize\x07': b'\x1b]1337;ReportCellSize=16;8\x1b\\'}
    else:
        attributes = {'sixel': b'\x1b[?1;2;4c', 'vt240': b'\x1b[?62;4;6c'}
        replies = {
            b'\x1b_Gi=1,a=q,t=d,f=24\x1b\\': b'\x1b_Gi=1;OK\x1b\\' if protocol == 'kitty' else b'\x1b_Gi=0;NO\x1b\\',
            b'\x1b[c': attributes.get(protocol, b'\x1b[?1;2c'),
            b'\x1b[14t': b'\x1b[4;128;320t',
        }
    first_image = configuration.get('first_image')
    frame = b'\x1b]1337;File='
    rows, cols = configuration.get('rows', 8), configuration.get('cols', 40)
    if 'rows' in configuration or 'cols' in configuration:
        graphics_env.update(LINES=str(rows), COLUMNS=str(cols))
    with tempfile.TemporaryFile() as stderr, ExitStack() as descriptors:
        master, slave = os.openpty()
        descriptors.callback(os.close, master)
        tty.setraw(slave)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', rows, cols, cols * 8, rows * 16))
        try:
            child = subprocess.Popen([executable, *case['argv']], cwd=workspace,
                                     env=graphics_env,
                                     stdin=subprocess.PIPE, stdout=slave, stderr=stderr, start_new_session=True,
                                     preexec_fn=partial(limit_files, process_file_limit(graphics_env)))
        finally:
            os.close(slave)
        result = bytearray()
        answered = set()
        interrupted = False
        try:
            try:
                child.stdin.write(input_bytes(case['stdin']))
                child.stdin.close()
            except BrokenPipeError:
                pass
            until = time.monotonic() + 5
            while time.monotonic() < until:
                ready, _, _ = select.select([master], [], [], max(0, until - time.monotonic()))
                if not ready:
                    break
                try:
                    chunk = os.read(master, 4096)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    break
                if not chunk:
                    break
                result.extend(chunk)
                if len(result) >= 65536:
                    return {'error': 'graphics_output_limit'}
                for query, reply in replies.items():
                    if query not in answered and query in result:
                        os.write(master, reply)
                        answered.add(query)
                if first_image and not interrupted and (start := result.find(frame)) >= 0 and b'\x07' in result[start:]:
                    try:
                        os.killpg(child.pid, signal.SIGINT)
                    except ProcessLookupError:
                        pass
                    interrupted = True
            child.wait(timeout=.5)
        except (OSError, subprocess.TimeoutExpired):
            return {'error': 'graphics_terminal_timeout'}
        finally:
            if child.poll() is None:
                stop_group(child)
        err = os.pread(stderr.fileno(), 65536, 0)
        if first_image and not interrupted:
            return {'error': 'graphics_image_not_observed'}
        if child.returncode < 0 or len(err) >= 65536:
            return {'error': 'signal_or_output_limit'}
        return {'exit': child.returncode, 'stdout': base64.b64encode(result).decode(),
                'stderr': base64.b64encode(err).decode()}


def file_state(workspace, name, assertion):
    path = workspace / name
    try:
        if not path.parent.resolve().is_relative_to(workspace):
            return 'other'
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return 'missing'
    if stat.S_ISDIR(info.st_mode):
        return 'directory'
    if not stat.S_ISREG(info.st_mode):
        return 'other'
    if assertion == 'presence':
        return 'file'
    if assertion == 'mode':
        return f'mode:{stat.S_IMODE(info.st_mode):04o}'
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        data = stream.read(MAX_OBSERVED_FILE + 1)
    if len(data) > MAX_OBSERVED_FILE:
        raise ValueError('observed_file_too_large')
    if assertion == 'lines':
        return f'lines:{len(data.splitlines())}'
    if assertion == 'paths':
        data = data.replace(os.fsencode(workspace) + b'/', b'<workspace>/')
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def file_snapshot(workspace, *, repository=False):
    files = {}
    visited = 0
    for parent, directories, names in os.walk(workspace):
        if repository and Path(parent) == workspace and '.git' in directories:
            directories.remove('.git')
        visited += len(directories) + len(names)
        if visited > 64:
            return None
        for name in names:
            path = Path(parent, name).relative_to(workspace).as_posix()
            try:
                state = file_state(workspace, path, 'content')
            except (OSError, ValueError, RuntimeError):
                continue
            if state.startswith('sha256:'):
                files[path] = state
    return files


SGR = re.compile(rb'(\x1b\[[0-9;:]*m)')
RATE = re.compile(rb'[ ]*\d+(?=(?:\x1b\[[0-9;:]*m)*[ ]*(?:WPM|CPM|KPM)\b)', re.I)


def terminal_frame(raw, projection, text=''):
    rows = raw.splitlines()
    while rows and not SGR.sub(b'', rows[-1]).strip():
        rows.pop()
    if not rows or not any(SGR.sub(b'', row).strip() for row in rows):
        return None
    if projection == 'activity':
        return True
    if projection == 'text':
        plain = SGR.sub(b'', b'\n'.join(rows))
        if isinstance(text, list):
            return [item.encode() in plain for item in text]
        return text.encode() in plain
    if projection == 'shape':
        for i, row in enumerate(rows):
            parts = SGR.split(row)
            for j in range(0, len(parts), 2):
                text = parts[j].decode('utf-8', errors='replace')
                parts[j] = ''.join('a' if char.isalpha() else '0' if char.isdigit() else char for char in text).encode()
            rows[i] = b''.join(parts)
    elif projection == 'rates':
        # Game timers can vary between launches. Keep the rest of the screen exact.
        for i, row in enumerate(rows):
            normalized, changes = RATE.subn(b' #', row)
            if changes:
                rows[i] = re.sub(rb' {2,}', b' ', normalized)
    return hashlib.sha256(b'\n'.join(rows)).hexdigest()


TERMINAL_LAUNCH = """
from pathlib import Path
import signal
import subprocess
import sys

pid_path, status_path, *command = sys.argv[1:]

def publish(path, value):
    target = Path(path)
    staging = target.with_suffix(".tmp")
    staging.write_text(str(value))
    staging.replace(target)

# Wait for the child even when the foreground terminal sends SIGINT to both.
signal.signal(signal.SIGINT, lambda *_: None)
child = subprocess.Popen(command)
publish(pid_path, child.pid)
code = child.wait()
publish(status_path, 128 - code if code < 0 else code)
"""


def terminal_number(path):
    try:
        return int(path.read_text())
    except FileNotFoundError:
        return None


def fixed_clock(env, epoch):
    clock = Path('/usr/local/lib/ve-fixed-clock.so')
    if not clock.is_file():
        return False
    env.update(LD_PRELOAD=str(clock), VE_TEST_EPOCH=str(epoch), TZ='UTC')
    return True


def invoke_terminal(executable, case, workspace, env):
    spec = case['terminal']
    target_env = {**env, 'TERM': spec.get('term', 'xterm-256color'), 'TZ': 'UTC'}
    if 'epoch' in spec and not fixed_clock(target_env, spec['epoch']):
        return {'error': 'no_fixed_clock'}
    # Start a private server with no user configuration. Quoting preserves argument boundaries.
    with tempfile.TemporaryDirectory(prefix='ve-terminal-') as tmp:
        command = ['tmux', '-S', tmp + '/socket', '-f', '/dev/null']
        pid_path, status_path = Path(tmp) / 'child.pid', Path(tmp) / 'child.status'
        argv = 'exec ' + shlex.join([
            sys.executable, '-c', TERMINAL_LAUNCH, str(pid_path), str(status_path),
            'env', '-i', *[f'{name}={value}' for name, value in target_env.items()], executable, *case['argv'],
        ])
        if source := spec.get('stdin_file'):
            argv += ' < ' + shlex.quote(str(workspace / source))
        if output := spec.get('stdout_file'):
            argv = 'set -C; ' + argv + ' > ' + shlex.quote(str(workspace / output))

        def tmux(*args, check=True):
            return subprocess.run([*command, *args], cwd=workspace, env=env, check=check,
                                  capture_output=True, timeout=3).stdout

        def status():
            return terminal_number(status_path)

        def keys(value):
            tmux('send-keys', '-H', *[f'{byte:02x}' for byte in value.encode()])

        def capture():
            screen = tmux('capture-pane', '-p', '-e')
            if spec.get('workspace_paths'):
                screen = screen.replace(os.fsencode(workspace), b'<workspace>')
                screen = screen.replace(os.fsencode(workspace.name), b'<workspace>')
            return terminal_frame(screen, spec['projection'], spec.get('text', ''))

        try:
            tmux('start-server', ';', 'set-option', '-g', 'default-shell', '/bin/sh', ';',
                 'set-option', '-g', 'remain-on-exit', 'on', ';',
                 'set-option', '-g', 'status', 'off', ';', 'new-session', '-d',
                 '-x', str(spec['cols']), '-y', str(spec['rows']), argv)
            settle = spec['settle_ms'] / 1000
            time.sleep(settle)
            initial = capture()
            for _ in range(3):
                if initial is not None or status() is not None:
                    break
                time.sleep(.12)
                initial = capture()
            if initial is None or status() is not None:
                return {'error': 'terminal_inactive'}
            frames = [initial]
            for action in spec['actions']:
                if isinstance(action, str):
                    keys(action)
                elif 'rows' in action:
                    tmux('resize-window', '-x', str(action['cols']), '-y', str(action['rows']))
                elif 'signal' in action:
                    pid = terminal_number(pid_path)
                    if pid is None or pid <= 1:
                        return {'error': 'invalid_terminal_process'}
                    try:
                        os.kill(pid, getattr(signal, 'SIG' + action['signal']))
                    except ProcessLookupError:
                        pass
                pause = action.get('wait_ms') if isinstance(action, dict) else None
                time.sleep(settle if pause is None else pause / 1000)
                if status() is not None:
                    frames.append(None)
                    break
                frame = capture()
                if status() is not None:
                    frames.append(None)
                    break
                frames.append(frame)
            termination = 'action'
            if status() is None:
                termination = 'key'
                keys(spec['quit'])
            expiry = time.monotonic() + max(.7, settle + .2)
            while (code := status()) is None and time.monotonic() < expiry:
                time.sleep(.025)
            if code is None and 'exit_signal' in spec:
                pid = terminal_number(pid_path)
                if pid is None or pid <= 1:
                    return {'error': 'invalid_terminal_process'}
                try:
                    os.kill(pid, getattr(signal, 'SIG' + spec['exit_signal']))
                    termination = 'signal'
                except ProcessLookupError:
                    pass
                expiry = time.monotonic() + 1.4
                while (code := status()) is None and time.monotonic() < expiry:
                    time.sleep(.025)
            if code is None:
                return {'error': 'terminal_did_not_exit'}
            if spec['projection'] == 'changes':
                frames = [frame is not None and (i == 0 or frame != frames[i - 1]) for i, frame in enumerate(frames)]
            body = json.dumps({'frames': frames, 'termination': termination}, separators=(',', ':')).encode()
            return {'exit': code, 'stdout': base64.b64encode(body).decode(), 'stderr': ''}
        except (OSError, subprocess.SubprocessError, ValueError):
            return {'error': 'terminal_probe_error'}
        finally:
            try:
                tmux('kill-server', check=False)
            except (FileNotFoundError, subprocess.SubprocessError):
                pass


DIAGNOSTIC_TIMESTAMP = re.compile(rb'(?im)^\d{4}[-/]\d\d[-/]\d\d[ T]\d\d:\d\d:\d\d'
                                  rb'(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)?[ \t]+'
                                  rb'(?=[^\r\n]*\b(?:error|invalid|failed|parse|unexpected|cannot|missing|eof)\b)')
GO_LOG_TIMESTAMP = re.compile(rb'(?m)^((?:\[[^\]\r\n]{1,32}\][ \t]+)?)'
                              rb'\d{4}/\d\d/\d\d \d\d:\d\d:\d\d(?:\.\d{1,9})?[ \t]+')
RUST_PANIC_PID = re.compile(rb"(?m)^(thread '[^'\r\n]{1,80}') \(\d{1,10}\)( panicked at )")


def normalize_diagnostics(value, style='diagnostic_timestamp'):
    if 'steps' in value:
        return {**value, 'steps': [normalize_diagnostics(step, style) for step in value['steps']]}
    if not value.get('stderr'):
        return value
    raw = base64.b64decode(value['stderr'])
    if style == 'go_log_timestamp':
        cleaned = GO_LOG_TIMESTAMP.sub(rb'\1', raw)
    elif style == 'rust_panic_pid':
        cleaned = RUST_PANIC_PID.sub(rb'\1\2', raw)
    else:
        cleaned = DIAGNOSTIC_TIMESTAMP.sub(b'', raw)
    return {**value, 'stderr': base64.b64encode(cleaned).decode()} if cleaned != raw else value


def execute(executable, case, profile=None, *, find_effects=False, profiler='gcov'):
    with loopback_fixture(case.get('loopback_http'), case.get('files', {})) as ready:
        if not ready:
            return {'error': 'loopback_fixture_unavailable'}
        try:
            value = execute_raw(executable, case, profile, find_effects=find_effects, profiler=profiler)
        except OSError as error:
            if error.errno != errno.ENOTEMPTY:
                raise
            # A child can still be closing or writing files as its workspace is removed.
            return {'error': 'workspace_cleanup_failed'}
    if case.get('stdout_normalizer') == 'icmp_timing':
        value = normalize_icmp(value)
    elif case.get('stdout_normalizer') in ('http_benchmark', 'http_download'):
        value = normalize_http_output(value, case['stdout_normalizer'])
    elif case.get('stdout_normalizer') == 'elapsed_footer':
        value = normalize_elapsed_footer(value)
    elif case.get('stdout_normalizer') == 'filesystem_ids':
        value = normalize_filesystem_ids(value)
    style = case.get('stderr_normalizer')
    return normalize_diagnostics(value, style) if style else value


def initialize_git(workspace, messages, env, tag, layout=None):
    settings = {**env, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0',
                'GIT_AUTHOR_NAME': 'Sample Developer', 'GIT_COMMITTER_NAME': 'Sample Developer',
                'GIT_AUTHOR_EMAIL': 'developer@example.invalid', 'GIT_COMMITTER_EMAIL': 'developer@example.invalid'}
    command = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false']

    def git(*args, day=1):
        date = f'2000-01-{day:02d}T12:00:00Z'
        subprocess.run([*command, *args], cwd=workspace, check=True, timeout=3, capture_output=True,
                       env={**settings, 'GIT_AUTHOR_DATE': date, 'GIT_COMMITTER_DATE': date})

    git('init', '-q', '--template=', '--initial-branch=main')
    for index, message in enumerate(messages, 1):
        if layout in ('branches', 'merge', 'changes', 'branch_graph', 'published_branches',
                      'interleaved_merges', 'dirty_branch_graph', 'wide_commit', 'branch_aliases'):
            (workspace / 've-history.txt').write_text('\n'.join(messages[:index]) + '\n')
            git('add', 've-history.txt')
        git('commit', '--allow-empty', '-qm', message, day=index)
        if index == 2:
            git('tag', tag, day=index)
    if layout in ('branches', 'merge', 'branch_graph', 'branch_aliases'):
        git('checkout', '-qb', 'topic', 'main~1')
        (workspace / 've-topic.txt').write_text('sample topic data\n')
        git('add', 've-topic.txt')
        git('commit', '-qm', 'feat: record topic data', day=len(messages) + 1)
        git('checkout', '-q', 'main')
        if layout in ('merge', 'branch_graph', 'branch_aliases'):
            git('merge', '--no-ff', '--no-edit', 'topic', day=len(messages) + 2)
        if layout in ('branch_graph', 'branch_aliases'):
            git('branch', 'release/preview')
            git('branch', 'release/a-long-descriptive-branch-name')
            git('checkout', '-qb', 'next/review', 'main~2')
            (workspace / 've-review.txt').write_text('independent review history\n')
            git('add', 've-review.txt')
            git('commit', '-qm', 'docs: separate review notes', day=len(messages) + 3)
            git('checkout', '-q', 'main')
        if layout == 'branch_aliases':
            for number in range(1, 14):
                git('branch', f'release-fixes/☀️-long-description-of-local-release-entry-{number:02d}')
    elif layout in ('interleaved_merges', 'dirty_branch_graph'):
        first_day = len(messages) + 1
        git('checkout', '-qb', 'fix/shared', 'main~1')
        (workspace / 've-hotfix.txt').write_text('shared documentation correction\n')
        git('add', 've-hotfix.txt')
        git('commit', '-qm', 'fix: preserve the shared note', day=first_day)
        for offset, label in enumerate(('one', 'two'), 1):
            branch = f'release/{label}'
            filename = f've-release-{label}.txt'
            day = first_day + offset * 2 - 1
            git('checkout', '-qb', branch, 'main')
            (workspace / filename).write_text(f'release {label} content\n')
            git('add', filename)
            git('commit', '-qm', f'docs: prepare release {label}', day=day)
            git('merge', '--no-ff', '--no-edit', 'fix/shared', day=day + 1)
        git('checkout', '-q', 'main')
        git('merge', '--no-ff', '--no-edit', 'release/one', 'release/two', day=first_day + 5)
        if layout == 'dirty_branch_graph':
            git('checkout', '-q', 'fix/shared')
            git('rm', '-q', 've-hotfix.txt')
    elif layout == 'wide_commit':
        directory = workspace / 've-many'
        directory.mkdir()
        for number in range(55):
            (directory / f'entry-{number:02}.txt').write_text(f'Fixture entry {number}\n')
        git('add', 've-many')
        git('commit', '-qm', 'docs: add a collection of local notes', day=len(messages) + 1)
    elif layout in ('local_remote', 'published_branches', 'diverged_remote'):
        git('init', '--bare', '-q', '--template=', '--initial-branch=main', 've-origin.git')
        git('remote', 'add', 'origin', './ve-origin.git')
        git('config', 'user.name', settings['GIT_AUTHOR_NAME'])
        git('config', 'user.email', settings['GIT_AUTHOR_EMAIL'])
        if layout == 'published_branches':
            git('branch', 'published-topic', 'main~1')
            git('push', '-q', 'origin', 'main', 'published-topic')
            git('branch', '-D', 'published-topic')
            git('fetch', '-q', 'origin')
        elif layout == 'diverged_remote':
            git('checkout', '-qb', 'incoming', 'main~1')
            git('commit', '--allow-empty', '-qm', 'docs: record an incoming change', day=len(messages) + 1)
            git('push', '-q', 'origin', 'incoming:main')
            git('checkout', '-q', 'main')
            git('branch', '-D', 'incoming')
    if layout in ('changes', 'dirty_branch_graph'):
        with (workspace / 've-history.txt').open('a') as modified:
            modified.write('Unstaged revision of the history fixture\n')
        (workspace / 've-staged.txt').write_text('Staged content for the local test\n')
        git('add', 've-staged.txt')


def normalize_icmp(value):
    if 'steps' in value:
        return {**value, 'steps': [normalize_icmp(step) for step in value['steps']]}
    if not value.get('stdout'):
        return value
    data = base64.b64decode(value['stdout'])
    data = re.sub(rb'\b(time|min|avg|max|stddev)([=<])\s*\d+(?:\.\d+)?\s*(?:ns|us|\xc2\xb5s|ms|s)\b',
                  rb'\1\2<timing>', data)
    data = re.sub(rb'(?<== )\s*\d+(?:\.\d+)?(?:\s*(?:ns|us|ms|s))?'
                  rb'(?:\s*/\s*\d+(?:\.\d+)?(?:\s*(?:ns|us|ms|s))?){2,3}', b'<timing>', data)
    return {**value, 'stdout': base64.b64encode(data).decode()}


def normalize_http_output(value, style):
    if 'steps' in value:
        return {**value, 'steps': [normalize_http_output(step, style) for step in value['steps']]}
    if not value.get('stdout'):
        return value
    raw = SGR.sub(b'', base64.b64decode(value['stdout']))
    if style == 'http_benchmark':
        selected = [line.strip() for line in raw.splitlines()
                    if re.search(rb'Total Data Received:|Response Size per Request:|\bresponses\b', line)]
    else:
        selected = [line.strip() for line in raw.splitlines()
                    if re.match(rb'(?:HTTP/\S+ \d{3}|Downloading to |Content-Length\s*:)', line, re.I)]
    data = b'\n'.join(sorted(selected)) if selected else raw
    return {**value, 'stdout': base64.b64encode(data).decode()}


def normalize_workspace_paths(value, workspace):
    prefix = re.compile(re.escape(os.fsencode(workspace)) + rb"(?=$|[/\s:'\"])")
    result = dict(value)
    for channel in ('stdout', 'stderr'):
        if data := value.get(channel):
            cleaned = prefix.sub(b'<workspace>', base64.b64decode(data))
            result[channel] = base64.b64encode(cleaned).decode()
    return result


def normalize_elapsed_footer(value):
    if 'steps' in value:
        return {**value, 'steps': [normalize_elapsed_footer(step) for step in value['steps']]}
    if not value.get('stdout'):
        return value
    raw = base64.b64decode(value['stdout'])
    data = re.sub(rb" \(took \d+\s*(ms|s)\)(?=[\r\n]*$)", rb' (took <duration> \1)', raw)
    return {**value, 'stdout': base64.b64encode(data).decode()} if data != raw else value


def normalize_filesystem_ids(value):
    if 'steps' in value:
        return {**value, 'steps': [normalize_filesystem_ids(step) for step in value['steps']]}
    if not value.get('stdout'):
        return value
    devices, inodes = {}, {}

    def normalize(match):
        device, inode, label = match.groups()
        device_index = devices.setdefault(device, len(devices) + 1)
        inode_index = inodes.setdefault((device, inode), len(inodes) + 1)
        return f'device-{device_index} inode-{inode_index} '.encode() + label

    raw = base64.b64decode(value['stdout'])
    data = re.sub(rb'(?m)^[ \t]*(\d+)[ \t]+(\d+)[ \t]+([^\r\n]+)', normalize, raw)
    return {**value, 'stdout': base64.b64encode(data).decode()} if data != raw else value


def create_filesystem_entries(workspace, entries):
    for name, entry in entries.items():
        path = workspace / name
        if entry['kind'] == 'directory':
            path.mkdir(parents=True, exist_ok=True)
            for index in range(1, entry.get('numbered_files', 0) + 1):
                child = path / f'file-{index:03d}.txt'
                with child.open('x', encoding='utf-8') as stream:
                    stream.write(f'List entry {index:03d}\n')
                os.utime(child, (946684800, 946684800))
            if entry.get('world_writable'):
                path.chmod(0o777)
            elif not entry.get('readable', True):
                path.chmod(0o300)
            if entry.get('sticky'):
                path.chmod(stat.S_IMODE(path.stat().st_mode) | stat.S_ISVTX)
            if entry.get('setgid'):
                path.chmod(stat.S_IMODE(path.stat().st_mode) | stat.S_ISGID)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            if entry['kind'] == 'symlink':
                target = workspace / entry['target']
                if not entry.get('absolute'):
                    target = os.path.relpath(target, path.parent)
                path.symlink_to(target)
            elif entry['kind'] == 'hardlink':
                path.hardlink_to(workspace / entry['target'])
            else:
                with path.open('xb') as stream:
                    stream.truncate(entry['size'])


def execute_raw(executable, case, profile=None, *, find_effects=False, profiler='gcov'):
    with tempfile.TemporaryDirectory(prefix='probe-') as temp:
        workspace = Path(temp)
        for name, body in case.get('files', {}).items():
            path = workspace / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(body, dict):
                path.write_bytes(base64.b64decode(body['base64'], validate=True))
            else:
                path.write_text(body, encoding='utf-8')
            if 'steps' in case or 'terminal' in case or 'http_server' in case:
                os.utime(path, (946684800, 946684800))
        if entries := case.get('filesystem'):
            create_filesystem_entries(workspace, entries)
        for name, epoch in case.get('fixture_mtimes', {}).items():
            os.utime(workspace / name, (epoch, epoch), follow_symlinks=False)
        env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': temp, 'LC_ALL': 'C.UTF-8', 'TERM': 'dumb',
               **case.get('environment', {})}
        if 'go.mod' in case.get('files', {}):
            env.update(GOPROXY='off', GOTOOLCHAIN='local', GOWORK='off', GOCACHE='/tmp/ve-go-fixture-cache')
            module_cache = Path('/opt/ve-go-mod')
            if module_cache.is_dir():
                env['GOMODCACHE'] = str(module_cache)
        if 'TMPDIR' in env:
            env['TMPDIR'] = temp
        for option in ('RIPGREP_CONFIG_PATH', 'XDG_CONFIG_HOME'):
            if option in env:
                env[option] = str(workspace / env[option])
        if 'fixed_epoch' in case and not fixed_clock(env, case['fixed_epoch']):
            return {'error': 'no_fixed_clock'}
        history = case.get('git_history')
        if history:
            try:
                initialize_git(workspace, history, env, case.get('git_tag', 'v0.1.0'), case.get('git_layout'))
            except (OSError, subprocess.SubprocessError):
                return {'error': 'git_fixture_failed'}
        if profile:
            if profiler == 'go':
                env['GOCOVERDIR'] = str(profile)
            elif profiler in ('llvm', 'llvm-continuous'):
                pattern = '%p-%m%c.profraw' if profiler == 'llvm-continuous' else '%p-%m.profraw'
                env['LLVM_PROFILE_FILE'] = str(profile / pattern)
            else:
                env.update(GCOV_PREFIX=str(profile), GCOV_PREFIX_STRIP='1')
        if 'terminal' in case:
            outcome = invoke_terminal(executable, case, workspace, env)
            if 'watch' in case and 'error' not in outcome:
                outcome['files'] = {path: file_state(workspace, path, mode) for path, mode in case['watch'].items()}
            return outcome
        if 'terminal_graphics' in case:
            return invoke_graphics(executable, case, workspace, env)
        if 'file_event' in case:
            return invoke_file_event(executable, case, workspace, env)
        if 'http_server' in case:
            return invoke_http_server(executable, case, workspace, env)
        if 'tcp_exchange' in case:
            return invoke_tcp_exchange(executable, case, workspace, env)

        def observed(step):
            value = invoke(executable, step, workspace, env)
            return normalize_workspace_paths(value, workspace) if case.get('workspace_paths') else value

        if 'steps' not in case:
            before = file_snapshot(workspace, repository=bool(history)) if find_effects else None
            value = observed(case)
            if before is not None and 'error' not in value and (
                    after := file_snapshot(workspace, repository=bool(history))) is not None:
                changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
                if 0 < len(changed) <= 6:
                    value['discovered_watch'] = dict.fromkeys(changed, 'content')
            return value
        observations = []
        for step in case['steps']:
            value = observed(step)
            if 'error' in value:
                return value
            try:
                value['files'] = {name: file_state(workspace, name, assertion)
                                  for name, assertion in case['watch'].items()}
            except (OSError, ValueError, RuntimeError):
                return {'error': 'file_observation_error'}
            observations.append(value)
        return {'steps': observations}


def gcov_measurement(source, counters, output, *, branches=False):
    """Read maintained source lines and optional branch edges, including zero hits."""
    notes = list(source.rglob('*.gcno'))
    if not notes:
        raise ValueError('No GCC coverage notes')
    output.mkdir()
    for note in notes:
        relative = note.relative_to(source)
        counter = counters / relative.with_suffix('.gcda')
        counter.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(note, counter.with_suffix('.gcno'))
    args = ['-j', '-b'] if branches else ['-j']
    subprocess.run(['gcov', *args, *[str(counters / p.relative_to(source)) for p in notes]], cwd=output,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
    measured, hit = set(), set()
    edges, taken = set(), set()
    for report in output.glob('*.gcov.json.gz'):
        with gzip.open(report, 'rt') as stream:
            result = json.load(stream)
        cwd = Path(result.get('current_working_directory') or source)
        for file in result['files']:
            try:
                path = (cwd / file['file']).resolve().relative_to(source)
            except ValueError:
                continue
            if any(part in {'vendor', 'third_party', 'node_modules'} for part in path.parts):
                continue
            for line in file['lines']:
                key = f"{path}:{line['line_number']}"
                measured.add(key)
                if line['count']:
                    hit.add(key)
                if branches:
                    for index, edge in enumerate(line.get('branches', [])):
                        if not edge.get('throw'):
                            branch = f"{key}:{report.name.removesuffix('.gcov.json.gz')}:{index}"
                            edges.add(branch)
                            if edge['count']:
                                taken.add(branch)
    if not measured:
        raise ValueError('No source lines in GCC output')
    return {'measured': sorted(measured), 'hit': sorted(hit),
            'measured_branches': sorted(edges), 'hit_branches': sorted(taken)}


def gcov_lines(source, counters, output):
    result = gcov_measurement(source, counters, output)
    return result['measured'], result['hit']


def go_measurement(source, counters, output):
    if not any(counters.glob('covmeta.*')) or not any(counters.glob('covcounters.*')):
        return [], []
    subprocess.run(['go', 'tool', 'covdata', 'textfmt', '-i=' + str(counters), '-o=' + str(output)],
                   check=True, timeout=20, capture_output=True)
    module = re.search(r'(?m)^module[ \t]+(\S+)', (source / 'go.mod').read_text())[1] + '/'
    measured, hit = set(), set()
    for line in output.read_text().splitlines():
        record = re.fullmatch(r'(.+):(\d+\.\d+,\d+\.\d+) (\d+) (\d+)', line)
        if not record or not record[1].startswith(module):
            continue
        path = record[1][len(module):]
        if not (source / path).is_file() or 'vendor' in Path(path).parts:
            continue
        slots = {f'{path}:{record[2]}#{i}' for i in range(int(record[3]))}
        measured.update(slots)
        if int(record[4]):
            hit.update(slots)
    return sorted(measured), sorted(hit)


def llvm_measurement(source, executable, counters, output):
    profiles = sorted(counters.glob('*.profraw'))
    if not profiles:
        return [], []
    subprocess.run(['llvm-profdata', 'merge', '-sparse', *map(str, profiles), '-o', str(output)],
                   check=True, timeout=25, capture_output=True)
    result = subprocess.run(['llvm-cov', 'export', '-format=lcov', '-skip-functions', '-skip-branches', '-skip-expansions',
                             '-instr-profile=' + str(output), str(executable)],
                            check=True, timeout=25, capture_output=True, text=True).stdout
    measured, hit = set(), set()
    path = None
    for line in result.splitlines():
        if line.startswith('SF:'):
            candidate = Path(line[3:])
            candidate = (source / candidate).resolve()
            path = candidate.relative_to(source) if candidate.is_relative_to(source) else None
            if path and any(part in ('vendor', 'target', 'third_party') for part in path.parts):
                path = None
        elif path and line.startswith('DA:'):
            number, count, *rest = line[3:].split(',')
            mark = f'{path}:{number}'
            measured.add(mark)
            if int(count):
                hit.add(mark)
    return sorted(measured), sorted(hit)


def profile_measurement(executable, counters, output, profiler, *, branches=False):
    source = Path(executable).parent
    if profiler in (True, 'gcov'):
        return gcov_measurement(source, counters, output, branches=branches)
    if profiler == 'go':
        measured, hit = go_measurement(source, counters, output)
    elif profiler in ('llvm', 'llvm-continuous'):
        measured, hit = llvm_measurement(source, executable, counters, output)
    else:
        raise ValueError('Unknown source coverage profiler.')
    return {'measured': measured, 'hit': hit, 'measured_branches': [], 'hit_branches': []}


def batch(executable, job):
    results = []
    inventory = False
    for case in job['cases']:
        if not job['coverage']:
            observed = execute(executable, case, find_effects=job.get('find_effects', False))
            watch = observed.pop('discovered_watch', None)
            results.append({'observed': observed, **({'watch': watch} if watch else {})})
            continue
        with tempfile.TemporaryDirectory(prefix='measure-') as temp:
            root = Path(temp)
            counters = root / 'counters'
            counters.mkdir()
            profiler = job['coverage']
            value = execute(executable, case, counters, profiler=profiler)
            if 'error' in value:
                results.append({'observed': value})
                continue
            measured = profile_measurement(executable, counters, root / 'reports', profiler, branches=job.get('branches', False))
            if inventory:
                measured['measured'] = []
                measured['measured_branches'] = []
            inventory = inventory or bool(measured['measured'])
            results.append({'observed': value, **measured})
    return results


if __name__ == '__main__':
    job = json.load(sys.stdin)
    result = batch(sys.argv[1], job) if 'cases' in job else execute(sys.argv[1], job)
    print(json.dumps(result))
