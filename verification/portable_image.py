"""Fetch digest-pinned Docker Hub layers and build the isolated SDK disk."""
from contextlib import contextmanager
import json
from pathlib import Path
import re
import shutil
import time
from urllib.request import Request, urlopen
from http.client import HTTPException

from .disk import create
from .docker_io import official_ref
from .lifecycle import key, locked, settle, sweep_root, write
from .catalog import digest, prepare_blobs
from .executor import EngineUnavailable

MEDIA = 'application/vnd.docker.distribution.manifest.v2+json'
OCI = 'application/vnd.oci.image.manifest.v1+json'
MIRRORS = ('mirror.ccs.tencentyun.com', 'dockerproxy.net', 'registry-1.docker.io')


def retrieve(name, folder, kind, identity, mirrors, expected=None):
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', identity):
        raise ValueError('Invalid OCI digest')
    dest = folder / identity[7:]
    if dest.is_file() and digest(dest) == dest.name:
        return dest
    tmp = dest.with_suffix('.part')
    for host in mirrors.copy():
        try:
            headers = {'Accept': MEDIA + ', ' + OCI} if kind == 'manifests' else {}
            if host == 'registry-1.docker.io':
                endpoint = 'https://auth.docker.io/token?service=registry.docker.io&scope=repository:' + name + ':pull'
                with urlopen(endpoint, timeout=8) as res:
                    headers['Authorization'] = 'Bearer ' + json.load(res)['token']
            url = f'https://{host}/v2/{name}/{kind}/{identity}'
            with urlopen(Request(url, headers=headers), timeout=40) as res, tmp.open('wb') as out:
                remaining = expected if expected is not None else 4 << 20
                while data := res.read(1024 * 1024):
                    remaining -= len(data)
                    if remaining < 0:
                        raise ValueError('oversized layer')
                    out.write(data)
            if (expected is not None and remaining) or digest(tmp) != dest.name:
                raise ValueError('Untrusted OCI content')
            tmp.replace(dest)
            mirrors.remove(host)
            mirrors.insert(0, host)
            return dest
        except (OSError, ValueError, KeyError, HTTPException):
            tmp.unlink(missing_ok=True)
    raise EngineUnavailable('无法下载或校验官方镜像内容 ' + identity[:19] + '。')


def prepare_image(cache, ref):
    name, identity = ref.split('@')
    if not re.fullmatch(r'programbench/[a-z0-9._-]+', name):
        raise ValueError('Only official ProgramBench images are supported.')
    store = cache / 'oci'
    blobs = store / 'blobs' / 'sha256'
    blobs.mkdir(parents=True, exist_ok=True)
    mirrors = list(MIRRORS)
    manifest = json.loads(retrieve(name, blobs, 'manifests', identity, mirrors).read_bytes())
    if manifest['schemaVersion'] != 2 or manifest.get('mediaType') not in (MEDIA, OCI):
        raise ValueError('Expected a pinned linux/amd64 image manifest')
    item = manifest['config']
    config = json.loads(retrieve(name, blobs, 'blobs', item['digest'], mirrors, item['size']).read_bytes())
    if config['os'] != 'linux' or config['architecture'] != 'amd64':
        raise ValueError('Expected linux/amd64')
    lower = cache / 'official.sqfs'
    record = cache / 'image.json'
    layers = None
    if not verified_lower(lower, record, ref):
        lower.unlink(missing_ok=True)
        layers = [retrieve(name, blobs, 'blobs', row['digest'], mirrors, row['size'])
                  for row in manifest['layers']]
    try:
        create(layers, cache / 'official.ext4', consume=True)
    except BaseException:
        if layers is not None:
            lower.unlink(missing_ok=True)
        raise
    write(cache / 'image.json', {'ref': ref, 'config': manifest['config']['digest'],
        'platform': 'linux/amd64', 'env': config['config']['Env'], 'layers': len(manifest['layers']),
        'squashfs_sha256': digest(lower)})


def verified_lower(lower, record, ref):
    if lower.is_symlink() or not lower.is_file() or not record.is_file():
        return False
    try:
        info = json.loads(record.read_bytes())
        return info['ref'] == ref and info['squashfs_sha256'] == digest(lower)
    except (ValueError, KeyError, TypeError):
        return False


def expire(data):
    sweep_root(Path(data) / '.uml-v1')
    # Compatibility with pre-upgrade leases.
    now = time.time()
    for path in (Path(data) / '.uml-v1').glob('*/lease.json'):
        with locked(path.parent, wait=False) as acquired:
            if acquired and path.exists() and json.loads(path.read_text())['expires'] <= now:
                shutil.rmtree(path.parent / 'cache', ignore_errors=True)
                if not (path.parent / 'cache').exists():
                    path.unlink()


class PortableResources:
    def __init__(self, data, task, candidate_image, out):
        self.data = data
        self.ref = official_ref(task, data, candidate_image=candidate_image)
        if '@sha256:' not in self.ref:
            raise EngineUnavailable('该任务没有已固定的官方镜像摘要，未运行候选代码。')
        self.owner = key(self.ref)
        self.task, self.out = task, out
        self.folder = Path(data) / '.uml-v1' / self.owner
        self.cache = self.folder / 'cache'
        self.summary = {}

    def sdk_tag(self):
        return None

    @contextmanager
    def lease(self):
        expire(self.data)
        with locked(self.folder):
            path = self.folder / 'state.json'
            record = json.loads(path.read_text()) if path.exists() else {'leases': {}, 'pending': []}
            (self.folder / 'lease.json').unlink(missing_ok=True)
            record['dirty'] = True
            write(path, record)
            audit = dict(engine='user-mode-linux', ref=self.ref)
            try:
                self.cache.mkdir(exist_ok=True)
                prepare_blobs(self.cache, self.task, seed=self.data)
                prepare_image(self.cache, self.ref)
                image = json.loads((self.cache / 'image.json').read_bytes())
                audit.update({key: value for key, value in image.items() if key != 'env'})
                yield self
            finally:
                record.pop('dirty')
                audit.update(settle(self, record, audit))
                write(self.out / 'resources.json', audit)
        sweep_root(self.folder.parent)
