"""PID 1 inside the disposable Linux guest. No platform API or credentials."""
import sys
sys.path.insert(0, "/")
from mailbox import Mailbox
from guest_streams import install_links, run_command
import ctypes
import fcntl
import json
import os
from pathlib import Path
import resource
import socket
import struct
import threading
import tty

libc = ctypes.CDLL(None, use_errno=True)
for fs, directory in (('proc', '/proc'), ('sysfs', '/sys'), ('devpts', '/dev/pts'), ('tmpfs', '/dev/shm')):
    os.makedirs(directory, exist_ok=True)
    if libc.mount(fs.encode(), directory.encode(), fs.encode(), 0, None):
        raise OSError(ctypes.get_errno(), directory)
install_links(Path('/dev'))
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
    fcntl.ioctl(control, 0x8914, struct.pack('16sH22x', b'lo', 1))
socket.sethostname('worker')
Path('/etc/hosts').write_text('127.0.0.1 localhost worker\n::1 localhost\n')
Path('/etc/resolv.conf').write_text('nameserver 127.0.0.1\noptions timeout:4 attempts:2\n')
line = os.open('/dev/ttyS0', os.O_RDWR | os.O_NOCTTY)
tty.setraw(line)
os.chmod('/dev/ttyS0', 0o600)
transport = Mailbox(os.open('/dev/ubdb', os.O_RDWR | os.O_DIRECT), line, guest=True)
send = transport.send
clients = {}
dns = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
dns.bind(('127.0.0.1', 53))
addresses = {}


def relay(key, client):
    try:
        while chunk := client.recv(65536):
            send(key, chunk)
    except OSError:
        pass
    finally:
        send(key)
        clients.pop(key, None)
        client.close()


def listen(port):
    with socket.socket() as server:
        server.bind(('127.0.0.1', port))
        server.listen(32)
        while True:
            client, _ = server.accept()
            key = (port << 16) + client.fileno()
            clients[key] = client
            threading.Thread(target=relay, args=(key, client), daemon=True).start()


def resolve():
    while True:
        data, addr = dns.recvfrom(4096)
        if len(data) >= 12:
            addresses[data[:2]] = addr
            send(53, data)


def execute(request, payload):
    user = request['uid']
    assert user == 1000
    # A guest command must not be able to load modules, mount hostfs,
    # access raw block devices, ptrace PID 1 or alter the control channel.
    args = ['setpriv', '--no-new-privs', '--bounding-set=-all', '--clear-groups',
            '--reuid', str(user), '--regid', str(user), '--', *request['args']]
    try:
        p = run_command(args, uid=user, payload=payload, merged=request['merged'],
                        cwd=request['cwd'], env=request['env'])
        for key, buf in ((2, p.stdout), (3, p.stderr)):
            for start in range(0, len(buf or b''), 65536):
                send(key, buf[start:start + 65536])
        send(1, str(p.returncode).encode())
    except Exception as exc:
        send(3, str(exc).encode())
        send(1, b'127')


def reap():
    # Reap processes orphaned by job shells, without racing subprocess.wait.
    import time
    while True:
        time.sleep(0.5)
        for child in Path('/proc/1/task/1/children').read_text().split():
            try:
                os.waitpid(int(child), os.WNOHANG)
            except ChildProcessError:
                pass


for port in (3128, 7310):
    threading.Thread(target=listen, args=(port,), daemon=True).start()
for func in (resolve, reap):
    threading.Thread(target=func, daemon=True).start()
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
threading.Thread(target=send, args=(1, b'ready'), daemon=True).start()
while True:
    key, data = transport.read()
    if key == 1:
        if data == b'halt':
            os.sync()
            libc.reboot(0x4321fedc)
            break
        header, payload = data.split(b'\0', 1)
        threading.Thread(target=execute, args=(json.loads(header), payload), daemon=True).start()
    elif key == 53:
        if addr := addresses.pop(data[:2], None):
            dns.sendto(data, addr)
    elif peer := clients.get(key):
        try:
            if data:
                peer.sendall(data)
            else:
                peer.shutdown(socket.SHUT_WR)
        except OSError:
            peer.close()
