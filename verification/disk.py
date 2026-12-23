"""Build a credential-free compressed root and a small writable UML boot disk."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from urllib.request import urlopen
from http.client import HTTPException

from .executor import EngineUnavailable
from .layers import compress

DEBIAN = ('https://mirrors.cloud.tencent.com/debian/pool/main/',
          'https://mirrors.tuna.tsinghua.edu.cn/debian/pool/main/',
          'https://deb.debian.org/debian/pool/main/')
MODULES = ('overlay.ko', 'squashfs.ko')


def package(folder, path, expected, components):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if all((folder / name).is_file() for name in components):
        return
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        archive = Path(tmp) / 'package.deb'
        for origin in DEBIAN:
            try:
                with urlopen(origin + path, timeout=35) as response, archive.open('wb') as out:
                    shutil.copyfileobj(response, out)
                with archive.open('rb') as src:
                    if hashlib.file_digest(src, 'sha256').hexdigest() != expected:
                        continue
                subprocess.run(['dpkg-deb', '-x', archive, tmp], check=True, timeout=60)
                files = {name: next(Path(tmp).glob(pattern)) for name, pattern in components.items()}
                for name, src in files.items():
                    src.replace(folder / name)
                return
            except (OSError, HTTPException, subprocess.SubprocessError):
                continue
    raise EngineUnavailable(f'无法下载或验证 Debian 组件 {path.split("/")[-1]}，未运行候选代码。')


def tools(folder):
    package(folder, 'u/user-mode-linux/user-mode-linux_6.1um4+b13_amd64.deb',
            '0ce700f835c385ab09860ad33137817402403a29e424177510244bd75a81c687',
            {'linux.uml': 'usr/bin/linux.uml',
             **{name: 'usr/lib/uml/modules/*/kernel/fs/*/' + name for name in MODULES}})
    package(folder, 's/squashfs-tools/squashfs-tools_4.5.1-1_amd64.deb',
            '3f96b16c9b985ea03cf70f90a05f4dc5c15039e845326f8f4293a3280fd0b2f4',
            {'mksquashfs': 'usr/bin/mksquashfs'})
    package(folder, 'b/busybox/busybox-static_1.35.0-4+deb12u1+b1_amd64.deb',
            '3d3fdbe91d4660c873e14b092c213fe81c1da6362daa236eb25d0171eb108744',
            {'busybox': 'bin/busybox'})


def boot_tree(root, folder):
    # These mounts belong to the guest kernel. The Pod never mounts an
    # image or shares a filesystem, credential directory or device tree.
    for name in ('lower', 'work', 'job', 'dev', 'upper'):
        (root / name).mkdir()
    for name in (*MODULES, 'busybox'):
        shutil.copy(folder / name, root / name)
    shutil.copy(Path(__file__).with_name('boot.sh'), root / 'init')
    (root / 'init').chmod(0o755)
    upper = root / 'upper'
    for name in ('dev', 'proc', 'sys', 'workspace', 'tmp', 'run', 'root', 'var/tmp'):
        (upper / name).mkdir(parents=True)
    for name in ('workspace', 'opt', 'home/agent'):
        directory = upper / name
        directory.mkdir(exist_ok=True, parents=True)
        os.chown(directory, 1000, 1000)
    # The controller runs with a private umask. Make guest system directories
    # traversable by the unprivileged worker, but never expose the outer tree.
    for directory in (root, *root.rglob('*')):
        if directory.is_dir():
            directory.chmod(0o755)
    for name in ('tmp', 'var/tmp'):
        (upper / name).chmod(0o1777)
    (upper / 'root').chmod(0o700)
    for name in ('guest.py', 'guest_streams.py', 'mailbox.py'):
        shutil.copyfile(Path(__file__).with_name(name), upper / name)
    init = '#!/bin/sh\nset -eu\n'
    (upper / 'init').write_text(init + 'exec /usr/bin/python3 -I -S -u /guest.py\n')
    (upper / 'init').chmod(0o755)


def create(layers, disk, *, consume=False):
    folder = disk.parent / 'kernel'
    tools(folder)
    lower = disk.with_suffix('.sqfs')
    with tempfile.TemporaryDirectory(dir=disk.parent) as tmp:
        root = Path(tmp) / 'boot'
        root.mkdir()
        boot_tree(root, folder)
        if layers is not None:
            compress(folder / 'mksquashfs', layers, lower, consume=consume)
        elif not lower.is_file():
            raise EngineUnavailable('缺少已校验的只读评测盘。')
        with disk.open('wb') as output:
            output.truncate(3072 << 20)
        subprocess.run(['mke2fs', '-q', '-t', 'ext4', '-m', '0', '-F', '-d', root, disk],
                       check=True, timeout=180)
        disk.chmod(0o600)
