"""Disposable User-mode Linux kernel, with a private block device and serial link."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import queue
import shutil
import signal
import secrets
import socket
import struct
import ipaddress
from concurrent.futures import ThreadPoolExecutor
from .job_gateway import Proxy
from . import job_gateway as gateway
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener
from time import monotonic
import subprocess
import tempfile
import threading
from .mailbox import Mailbox

from .executor import EngineUnavailable
DEFAULT_PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'


def guest_memory(root, limit_path=Path('/proc/sys/vm/max_map_count')):
    """Bound UML's per-process host VMAs without changing any host sysctl."""
    try:
        limit = int(limit_path.read_text())
    except (OSError, ValueError):
        limit = 65530
    if limit >= 131072:
        return ['mem=1024M']
    # UML maps individual guest pages into a host process. With a 64K VMA
    # limit, a process can exhaust those mappings well before the guest OOMs.
    # Keep resident user pages below the limit and page out cold data.
    swap = root / 'tmp/swap'
    with swap.open('xb') as out:
        os.fchmod(out.fileno(), 0o600)
        os.fchown(out.fileno(), 65534, 65534)
        out.truncate(896 << 20)
    return ['mem=264M', 'ubd3=/tmp/swap']


def attach_disk(root, source, snapshot):
    # A nested path is required by UML when it resolves the directory of
    # the backing file. No guest can access the host directory itself.
    image = root / 'image'
    image.mkdir()
    image.chmod(0o755)
    backing = image / 'base'
    os.link(source, backing)
    if snapshot:
        # Read-only to the kernel uid. All writes go to a private sparse
        # change file inside this guest's chroot, removed at shutdown.
        os.chown(backing, 0, 65534)
        backing.chmod(0o440)
        return '/tmp/delta,/image/base'
    # Only a private build may modify the disk before the compile snapshot.
    os.chown(backing, 65534, 65534)
    backing.chmod(0o600)
    return '/image/base'


class Guest:
    def __init__(self, disk, *, snapshot=True, online=True, env=None):
        self.env = dict(PATH=DEFAULT_PATH, HOME='/tmp', LANG='C.UTF-8')
        self.env.update(env or {})
        self.online = online
        if online:
            configure_proxy()
        if online:
            for key in ('http_proxy', 'https_proxy', 'HTTP_PROXY', 'HTTPS_PROXY'):
                self.env[key] = 'http://127.0.0.1:3128'
            self.env['no_proxy'] = self.env['NO_PROXY'] = '127.0.0.1,localhost,::1,.invalid'
        self.disk, self.snapshot = Path(disk), snapshot
        self.ports = {3128: None} if online else {}
        self.messages = queue.Queue(maxsize=512)
        self.stack = ExitStack()


    def __enter__(self):
        try:
            self.start()
            return self
        except BaseException:
            self.close()
            raise

    def close(self):
        self.stack.close()

    def __exit__(self, *exc):
        self.close()

    def start(self):
        # The outer chroot contains only the kernel, dynamic loader and job
        # disk. Never copy /etc, environment, tokens or mounts from a live Pod.
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(dir=self.disk.parent)))
        for path in ('tmp', 'lib64', 'lib/x86_64-linux-gnu'):
            (root / path).mkdir(parents=True)
        for directory in (root, root / 'lib', root / 'lib64', root / 'lib/x86_64-linux-gnu'):
            directory.chmod(0o755)
        os.chown(root / 'tmp', 65534, 65534)
        for path in ('/lib64/ld-linux-x86-64.so.2', '/lib/x86_64-linux-gnu/libc.so.6'):
            shutil.copy(path, root / path[1:])
        kernel = self.disk.parent / 'kernel/linux.uml'
        try:
            os.link(kernel, root / 'linux')
        except OSError:  # The runtime and task state may be on different volumes.
            shutil.copy(kernel, root / 'linux')
        if not os.stat(root / 'linux').st_mode & 0o001:
            # Do not change permissions through a shared kernel link.
            (root / 'linux').unlink()
            shutil.copy(kernel, root / 'linux')
            (root / 'linux').chmod(0o755)
        device = attach_disk(root, self.disk, self.snapshot)
        lower = self.disk.with_suffix('.sqfs')
        os.chown(lower, 0, 65534)
        lower.chmod(0o440)
        os.link(lower, root / 'image/lower')
        disk = self.stack.enter_context((root / 'bus').open('w+b'))
        disk.truncate(512 * 1024)
        os.chown(root / 'bus', 65534, 65534)
        self.sock, child = socket.socketpair()
        self.stack.callback(self.sock.close)
        self.bus = Mailbox(disk.fileno(), self.sock.fileno(), guest=False)
        self.send = self.bus.send
        with child:
            fd = child.fileno()
            command = ['setpriv', '--no-new-privs', 'chroot', '--userspec=65534:65534', '--groups=65534',
                       str(root), '/linux', *guest_memory(root), 'con=null', 'con0=fd:0,fd:1', 'ssl=null',
                       f'ssl0=fd:{fd},fd:{fd}', 'ubd0=' + device, 'ubd1=/bus',
                       'ubd2r=/image/lower', 'root=/dev/ubda', 'rw',
                       'init=/init', 'hostfs=/nonexistent', 'panic=1', 'quiet']
            # UML runs a single vCPU. Keep its kernel and traced workers on one
            # allowed processor to avoid cross-core round trips on every syscall.
            # Never change the controller affinity or guest/application clocks.
            if shutil.which('taskset', path=DEFAULT_PATH):
                cpu = secrets.choice(sorted(os.sched_getaffinity(0)))
                command = ['taskset', '--cpu-list', str(cpu), *command]
            boot = self.boot = self.stack.enter_context(tempfile.TemporaryFile())
            self.proc = subprocess.Popen(command, pass_fds=(fd,), stdin=subprocess.DEVNULL,
                stdout=boot, stderr=boot, start_new_session=True,
                env={'PATH': DEFAULT_PATH, 'HOME': '/tmp', 'TMPDIR': '/tmp'})
        self.pool = self.stack.enter_context(ThreadPoolExecutor(max_workers=8))
        self.stack.callback(self.stop)
        threading.Thread(target=self.receive, daemon=True).start()
        try:
            if self.take(45) != (1, b'ready'):
                raise ValueError('User-mode Linux 初始化握手失败。')
        except ValueError as exc:
            # Boot diagnostics must not include controller paths or job output.
            output = os.pread(boot.fileno(), 65536, 0).lower()
            reasons = [(b'no space left', '临时盘空间不足'),
                       (b'ptrace', '内核无法跟踪自身的子进程'),
                       (b'failed to change root', '无法切换至隔离目录'),
                       (b'permission denied', '缺少启动权限'),
                       (b'operation not permitted', '运行策略拒绝了启动操作'),
                       (b'cannot allocate memory', '可用内存不足'),
                       (b'unable to mount root', '无法加载工作盘'),
                       (b'kernel panic', '来宾内核启动失败')]
            for marker, reason in reasons:
                if marker in output:
                    raise EngineUnavailable(f'User-mode Linux 启动失败，{reason}。') from None
            raise EngineUnavailable(str(exc)) from None

    def stop(self):
        try:
            if self.proc.poll() is None:
                os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.wait(timeout=10)

    def halt(self):
        self.send(1, b'halt')
        if self.proc.wait(timeout=35):
            raise ValueError('Linux 构建快照未能正常关机。')

    def receive(self):
        peers = {}
        try:
            while True:
                key, data = self.bus.read()
                if key in (1, 2, 3):
                    self.messages.put((key, data))
                elif key == 53 and self.online:
                    self.pool.submit(self.dns, data)
                elif key >> 16 in self.ports:
                    if key not in peers and data and len(peers) < 64:
                        if key >> 16 == 3128:
                            conn, handler = socket.socketpair()
                            self.pool.submit(serve, handler)
                        else:
                            conn = socket.create_connection(('127.0.0.1', self.ports[key >> 16]), timeout=110)
                        peers[key] = conn
                        threading.Thread(target=self.forward, args=(key, conn, peers), daemon=True).start()
                    if peer := peers.get(key):
                        try:
                            if data:
                                peer.sendall(data)
                            else:
                                peer.shutdown(socket.SHUT_WR)
                        except OSError:
                            peer.close()
                elif data:
                    self.pool.submit(self.send, key, b'')
        except (OSError, EOFError, ValueError):
            pass
        finally:
            for peer in list(peers.values()):
                peer.close()
            self.messages.put(None)

    def dns(self, data):
        # Only public IPv4 records. Never forward arbitrary DNS packets or
        # resolve unqualified names through a cluster search domain.
        if len(data) < 17 or data[4:6] != b'\x00\x01':
            return
        end = data.find(b'\x00', 12)
        if not 12 < end <= 266 or len(data) < end + 5:
            return
        pos, labels = 12, []
        while pos < end:
            n = data[pos]
            if not 0 < n < 64 or pos + n >= end:
                return
            labels.append(data[pos+1:pos+1+n])
            pos += n+1
        answer, flags = b'', 0x8180
        try:
            if data[end+1:end+5] == b'\0\1\0\1':
                ip = public(b'.'.join(labels).decode('ascii'))
                answer = struct.pack('!HHHIH4s', 0xc00c, 1, 1, 60, 4, socket.inet_aton(ip))
        except (OSError, ValueError):
            flags = 0x8183
        reply = data[:2] + struct.pack('!5H', flags, 1, int(bool(answer)), 0, 0) + data[12:end+5] + answer
        self.send(53, reply)

    def forward(self, key, conn, peers):
        try:
            with conn:
                while data := conn.recv(16384):
                    self.send(key, data)
        except OSError:
            pass
        finally:
            peers.pop(key, None)
            try:
                self.send(key, b'')
            except OSError:
                pass

    def take(self, timeout):
        try:
            value = self.messages.get(timeout=timeout)
        except queue.Empty:
            raise ValueError('User-mode Linux 响应超时。') from None
        if value is None:
            raise ValueError('User-mode Linux 已退出，请检查 Pod 的子进程跟踪权限、内存及磁盘。')
        return value

    def run(self, args, *, input=b'', env=None, cwd='/workspace', uid=1000, timeout=60, merged=False):
        import time
        header = dict(uid=uid, args=args, env={**self.env, **(env or {})}, cwd=cwd, merged=merged)
        self.send(1, json.dumps(header).encode() + b'\0' + input)
        end = time.monotonic() + timeout
        out, err = bytearray(), bytearray()
        while True:
            key, data = self.take(max(0, end - time.monotonic()))
            if key == 1:
                if int(data) == -9 and b'do_syscall_stub : ret = -12' in os.pread(self.boot.fileno(), 65536, 0):
                    raise EngineUnavailable('隔离内核无法映射工作进程的内存页，本次运行中止。')
                return subprocess.CompletedProcess(args, int(data), bytes(out), bytes(err))
            (out if key == 2 else err).extend(data)
            if len(out) + len(err) > 128 << 20:
                raise ValueError('Linux 任务输出超过上限。')


def public(host):
    import re
    host = host.lower().rstrip('.')
    if (not re.fullmatch(r'[a-z0-9_-]+(?:[.][a-z0-9_-]+)+', host)
            or host.endswith(('.invalid', '.internal', '.local', '.localhost', '.svc'))):
        raise PermissionError('public name required')
    if gateway.upstream:
        try:
            return gateway.resolve_public(host, int(monotonic() // 300))
        except LookupError as exc:
            raise PermissionError('public name required') from exc
    ip = ipaddress.ip_address(socket.gethostbyname(host + '.'))
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise PermissionError('public IPv4 required')
    return str(ip)


class PublicProxy(Proxy):
    def connect(self, target, port):
        if gateway.upstream:
            return gateway.connect_public(target, port)
        return socket.create_connection((public(target), port), timeout=15)


def serve(handler):
    with handler:
        PublicProxy(handler, ('127.0.0.1', 0), None)


def configure_proxy():
    url = os.getenv('VE_UPSTREAM_PROXY') or os.getenv('https_proxy') or os.getenv('HTTPS_PROXY')
    proxy = urlsplit(url) if url else None
    if proxy and (proxy.scheme != 'http' or not proxy.hostname or not proxy.port or proxy.username):
        raise ValueError('Expected an unauthenticated HTTP proxy.')
    gateway.upstream = proxy
    if proxy:
        gateway.opener = build_opener(ProxyHandler({'https': url}))
        gateway.doh_json = gateway.https_endpoints('PB_DOH_JSON_ENDPOINT', 'https://dns.google/resolve',
            'https://cloudflare-dns.com/dns-query', 'https://dns.alidns.com/resolve')
