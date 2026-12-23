"""Stage a pinned executable separately from the source submission contract."""
import gzip
import hashlib
import io
import struct
import tarfile

from .catalog import digest
from .source import MAX_COMPRESSED, MAX_FILES, MAX_SOURCE, safe_path

MAGIC = b'\x7fELF'
MAX_BINARY = 32 * 1024 * 1024
ARCHIVE = 'direct-elf.tar.gz'
PAYLOAD = 'candidate.elf'


def describe(path, data):
    """Check the target ABI and a file-backed executable entry point without executing the file."""
    if (not 64 <= len(data) <= MAX_BINARY or not data.startswith(MAGIC + b'\x02\x01\x01')
            or data[7] not in (0, 3)):
        raise ValueError('仅支持 32 MiB 以内的 Linux x86-64 ELF 可执行文件。')
    kind, machine, version, entry, offset = struct.unpack_from('<HHIQQ', data, 16)
    header, stride, count = struct.unpack_from('<HHH', data, 52)
    if (kind not in (2, 3) or machine != 62 or version != 1 or not entry or header != 64 or
            stride != 56 or offset < header or not 0 < count < 65535 or offset + count * stride > len(data)):
        raise ValueError('ELF 文件头无效或与 Linux x86-64 评测环境不兼容。')
    found = False
    for index in range(count):
        tag, flags, start, address, _, size, memory, _ = struct.unpack_from('<II6Q', data, offset + index * stride)
        if tag == 1:  # PT_LOAD
            if size > memory or start + size > len(data):
                raise ValueError('ELF 加载段越界或文件不完整。')
            if flags & 1 and address <= entry < address + size:
                found = True
    if not found:
        raise ValueError('ELF 入口不在可执行段内。')
    return {'path': path, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}


def stage(data, binary, out):
    """Only the verified bytes enter the guest. Never extract a repository tree on the host."""
    if not data or len(data) > MAX_COMPRESSED:
        raise ValueError('候选归档大小不符合要求。')
    target = safe_path(binary['path'])
    root = payload = None
    size = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode='r|gz') as archive:
        for index, row in enumerate(archive):
            size += row.size
            if index >= MAX_FILES or row.size < 0 or size > MAX_SOURCE:
                raise ValueError('候选归档超出容量限制。')
            path = safe_path(row.name)
            root = root or path.parts[0]
            if path.parts[0] != root:
                raise ValueError('候选归档存在多个根目录。')
            if path.relative_to(root) != target:
                continue
            if (payload is not None or row.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                    or not row.mode & 0o111 or row.size > MAX_BINARY):
                raise ValueError('ELF 候选必须是唯一的、具有执行权限的普通文件。')
            payload = archive.extractfile(row).read()
    if payload is None or describe(target.as_posix(), payload) != binary:
        raise ValueError('归档中的 ELF 与 PR 固定提交不一致。')
    path = out / ARCHIVE
    with (path.open('wb') as file, gzip.GzipFile(filename='', mode='wb', fileobj=file, mtime=0) as gz,
          tarfile.open(fileobj=gz, mode='w|') as archive):
        info = tarfile.TarInfo(PAYLOAD)
        info.size, info.mode = len(payload), 0o755
        archive.addfile(info, io.BytesIO(payload))
    return {'source_kind': 'binary', 'build_recipe': 'direct-elf', 'binary': binary,
            'submission_sha256': digest(path), 'file_count': 1}
