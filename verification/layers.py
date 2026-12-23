"""Stream verified OCI layers into a compressed guest disk without host extraction."""
from contextlib import contextmanager
import gzip
import os
from pathlib import PurePosixPath
import subprocess
import tarfile

from .executor import EngineUnavailable


class FinalRead:
    """Return disk blocks as the last sequential read moves past them."""
    BLOCK = 16 << 20

    def __init__(self, raw):
        self.raw = raw
        self.released = 0
        self.enabled = True

    def read(self, size=-1):
        data = self.raw.read(size)
        # Only a descriptor with no directory entries can be reclaimed. In
        # particular, never modify a shared cache, symlink target or hardlink.
        if self.enabled and self.raw.tell() - self.released >= self.BLOCK:
            try:
                if os.fstat(self.raw.fileno()).st_nlink == 0:
                    result = subprocess.run(
                        ['/usr/bin/fallocate', '--punch-hole', '--offset', str(self.released),
                         '--length', str(self.BLOCK), '/proc/self/fd/0'],
                        stdin=self.raw, stderr=subprocess.DEVNULL, timeout=5)
                    self.enabled = result.returncode == 0
                    self.released += self.BLOCK
                else:
                    self.enabled = False
            except (OSError, subprocess.SubprocessError):
                # On filesystems without hole punching, close releases the layer.
                self.enabled = False
        return data


@contextmanager
def members(layer, *, final=False):
    with layer.open('rb') as raw:
        if final:
            layer.unlink()
        reader = FinalRead(raw) if final else raw
        with gzip.GzipFile(fileobj=reader, mode='rb') as source, tarfile.open(
                fileobj=source, mode='r|', bufsize=256 << 10) as archive:
            yield archive


def relative(value):
    path = PurePosixPath(value)
    if path.is_absolute() or '..' in path.parts:
        raise ValueError('Unsafe image path.')
    return str(path)


def index_layers(layers):
    """Map each visible path to its last header. Whiteouts affect lower layers only."""
    visible = {}
    for number, layer in enumerate(layers):
        current, hidden = {}, set()
        with members(layer) as archive:
            for i, info in enumerate(archive):
                archive.members.clear()
                name = relative(info.name)
                if name == '.':
                    continue
                path = PurePosixPath(name)
                if path.name == '.wh..wh..opq':
                    parent = str(path.parent)
                    hidden.add('' if parent == '.' else parent + '/')
                elif path.name.startswith('.wh.'):
                    target = str(path.parent / path.name[4:])
                    visible.pop(target, None)
                    hidden.add(target + '/')
                else:
                    if name in visible and visible[name][2] and not info.isdir():
                        hidden.add(name + '/')
                    current[name] = (number, i, info.isdir())
        if hidden:
            prefixes = tuple(hidden)
            visible = {k: v for k, v in visible.items() if not k.startswith(prefixes)}
        visible.update(current)
    return visible


def stream(layers, destination, *, consume=False):
    visible = index_layers(layers)
    with tarfile.open(fileobj=destination, mode='w|', bufsize=256 << 10) as output:
        for number, layer in enumerate(layers):
            # Only private, verified staging layers opt in. Digests may repeat.
            final = consume and layer not in layers[number + 1:]
            with members(layer, final=final) as archive:
                for i, info in enumerate(archive):
                    archive.members.clear()
                    name = relative(info.name)
                    if visible.get(name, ())[:2] != (number, i):
                        continue
                    if info.islnk():
                        target = visible.get(relative(info.linkname))
                        if not target or target[:2] >= (number, i):
                            raise ValueError('Unresolved hard link in guest image.')
                    info.name = name
                    info.pax_headers.pop('path', None)
                    output.addfile(info, archive.extractfile(info) if info.isfile() else None)


def compress(tool, layers, target, *, consume=False):
    # Only pinned image tar streams enter mksquashfs. Never extract an OCI
    # member to the controller's filesystem or follow an image symlink.
    cmd = [str(tool), '-', str(target), '-tar', '-noappend', '-quiet', '-no-progress',
           '-processors', '2', '-mem', '96M', '-comp', 'zstd', '-Xcompression-level', '4',
           '-exit-on-error']
    try:
        with subprocess.Popen(cmd, stdin=subprocess.PIPE) as process:
            try:
                with process.stdin as out:
                    stream(layers, out, consume=consume)
                if process.wait(timeout=180):
                    raise EngineUnavailable('无法生成隔离环境的只读压缩盘。')
            finally:
                if process.poll() is None:
                    process.kill()
    except (OSError, EOFError, tarfile.TarError, subprocess.SubprocessError) as exc:
        raise EngineUnavailable(f'隔离工作盘生成失败（{type(exc).__name__}），请检查镜像格式和可用磁盘。') from exc
    target.chmod(0o440)
