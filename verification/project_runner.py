"""Offline project checks. Candidate files only enter the disposable worker."""
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import tempfile
import uuid

from . import disk
from .docker_io import cleanup, docker
from .executor import EngineUnavailable
from .portable import Guest
from .sandbox import SANDBOX, repo_image

# Run in an isolated interpreter outside the checkout. Never interpolate a path,
# a model response, or the PR description into an executable command string.
_RUN = r'''
import json, os, resource, shutil, subprocess, sys, tarfile, tempfile
resource.setrlimit(resource.RLIMIT_FSIZE, (192 << 20, 192 << 20))
os.umask(0o077)
with tempfile.TemporaryDirectory() as work:
    os.chdir(work)
    os.environ.update(HOME=work, TMPDIR='/tmp', PYTHONDONTWRITEBYTECODE='1')
    with tarfile.open(fileobj=sys.stdin.buffer, mode='r|gz') as tar:
        tar.extractall(filter='data')
    cmd = sys.argv[1:]
    if not shutil.which(cmd[0]):
        print(json.dumps(dict(missing=cmd[0])))
    else:
        with tempfile.TemporaryFile() as log:
            result = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            size = log.tell()
            log.seek(max(0, size - 16384))
            print(json.dumps(dict(exit=result.returncode, truncated=size>16384,
                                  output=log.read().decode('utf8','replace'))))
'''


def project_disk(folder):
    """Prepare the UML system from the template's Python and system libraries only."""
    target = folder / 'project.ext4'
    kernel = folder / 'kernel'
    disk.tools(kernel)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        root = Path(tmp)
        # No controller checkout, settings, site packages, service-account or /proc.
        paths = ['lib', 'lib64', 'usr/lib/x86_64-linux-gnu', 'usr/lib64',
                 'usr/local/bin/python3.12', 'usr/local/lib/libpython3.12.so.1.0',
                 'usr/bin/dash', 'usr/bin/setpriv', 'usr/bin/env', 'usr/bin/bash',
                 'usr/bin/cat', 'usr/bin/grep', 'usr/bin/sed', 'usr/bin/sort',
                 'usr/bin/mkdir', 'usr/bin/rm', 'usr/bin/cp', 'usr/bin/ls',
                 'usr/bin/diff', 'etc/ld.so.cache']
        subprocess.run(['cp', '-a', '--parents', *[n for n in paths if Path('/', n).exists()], root],
                       cwd='/', check=True, timeout=60)
        library = 'usr/local/lib/python3.12'
        (root / library).mkdir()
        subprocess.run(['cp', '-a', '--parents',
                        *[str(p.relative_to('/')) for p in Path('/', library).iterdir()
                          if p.name not in ('site-packages', 'dist-packages', '__pycache__')], root],
                       cwd='/', check=True, timeout=60)
        for file in ('usr/bin/python3', 'usr/bin/python', 'usr/local/bin/python3'):
            (root / file).symlink_to('/usr/local/bin/python3.12')
        (root / 'bin').symlink_to('usr/bin')
        (root / 'usr/bin/sh').symlink_to('dash')
        (root / 'etc/passwd').write_text('root:x:0:0::/root:/bin/sh\nagent:x:1000:1000::/home/agent:/bin/sh\n')
        for folder_name in ('usr', 'usr/local', 'usr/local/lib', library, 'etc'):
            (root / folder_name).chmod(0o755)
        root.chmod(0o755)
        subprocess.run([kernel / 'mksquashfs', root, target.with_suffix('.sqfs'),
                        '-noappend', '-quiet', '-no-progress', '-processors', '2', '-mem', '96M',
                        '-comp', 'zstd', '-Xcompression-level', '3', '-exit-on-error'],
                       check=True, timeout=120)
    disk.create(None, target)
    return target


@contextmanager
def runner(mode, source, out):
    with tempfile.TemporaryDirectory(dir=out) as folder:
        if mode == 'docker':
            image = repo_image()
        elif mode == 'uml':
            drive = project_disk(Path(folder))
        else:
            raise EngineUnavailable('无可用的项目测试隔离环境。')

        def run(command):
            params = ['-I', '-S', '-c', _RUN, *command]
            if mode == 'docker':
                name = 've-project-' + uuid.uuid4().hex[:16]
                try:
                    raw = docker('run', '--rm', '-i', '--name', name, *SANDBOX, '--read-only',
                                 '--tmpfs', '/tmp:rw,exec,nosuid,nodev,size=512m,mode=1777',
                                 '--user', '65534:65534', '--workdir', '/tmp',
                                 '--entrypoint', 'python3', image, *params,
                                 input=source, timeout=180)
                finally:
                    cleanup('rm', '-f', name)
            else:
                with Guest(drive, online=False) as guest:
                    proc = guest.run(['python3', *params], input=source, timeout=180)
                    proc.check_returncode()
                    raw = proc.stdout
            result = json.loads(raw)
            if result.get('missing'):
                raise EngineUnavailable('项目环境缺少工具 ' + command[0] + '，请使用提供该工具的 Docker 测试镜像。')
            return result

        yield run
