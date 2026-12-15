"""Per-Docker-engine, locked resource leases for ProgramBench Agent runs."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import uuid

from .catalog import LOCK
from .docker_io import docker, official_ref

ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)
LABEL = 'verification.owner'


def retention():
    seconds = int(os.getenv('VE_RESOURCE_TTL_SECONDS', '86400'))
    if seconds <= 0:
        raise ValueError('VE_RESOURCE_TTL_SECONDS must be positive.')
    return seconds


def write(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, sort_keys=True, indent=2) + '\n')
    tmp.replace(path)


def key(text):
    return hashlib.sha256(text.encode()).hexdigest()


def engine_root(data):
    identity = docker('info', '--format', '{{.ID}}').decode().strip()
    if not identity or identity == '<no value>':
        raise ValueError('Missing Docker engine identity.')
    return Path(data) / '.managed-v1' / key(identity)


@contextmanager
def locked(folder, *, wait=True):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'lock').open('a') as guard:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
        else:
            yield True


def inspect_image(ref):
    try:
        return json.loads(docker('image', 'inspect', ref))[0]
    except subprocess.CalledProcessError as error:
        # Never infer ownership from a daemon/network/permissions failure.
        if b'no such image' not in (error.stderr or b'').lower():
            raise
        return None


def remove_ref(ref, image_id, *, original=False):
    image = inspect_image(ref)
    if not image or image['Id'] != image_id:
        return 'absent-or-replaced'
    if original:
        digests = set(image.get('RepoDigests') or [])
        pinned = {ref} if '@sha256:' in ref else {d for d in digests if d.startswith(ref.rsplit(':', 1)[0] + '@')}
        if (set(image.get('RepoTags') or []) - {ref} or digests != pinned or len(pinned) != 1):
            return 'shared'
        if docker('ps', '-aq', '--filter', 'ancestor=' + image_id):
            return 'in-use'
    # Always remove an exact reference, never force-remove an image ID.
    docker('image', 'rm', '--no-prune', ref)
    return 'removed'


def cleanup_ephemeral(owner):
    """Recover leftovers after SDK/worker interruption, including compiled snapshots."""
    if not re.fullmatch('[a-f0-9]{32}', owner):
        raise ValueError('Invalid resource owner.')
    selector = 'label=' + LABEL + '=' + owner
    removed = []
    for kind in ('container', 'network', 'volume'):
        flags = ['-aq', '--no-trunc'] if kind == 'container' else ['-q']
        for item in docker(kind, 'ls', *flags, '--filter', selector).decode().split():
            info = json.loads(docker(kind, 'inspect', item))[0]
            labels = info['Config']['Labels'] if kind == 'container' else info['Labels']
            if (labels or {}).get(LABEL) != owner:
                continue
            docker(kind, 'rm', *(['-f', '-v'] if kind == 'container' else []), item)
            removed.append([kind, item])
    for image in set(docker('image', 'ls', '--no-trunc', '-aq', '--filter', selector).decode().split()):
        info = inspect_image(image)
        if not info or (info['Config'].get('Labels') or {}).get(LABEL) != owner:
            continue
        for ref in info.get('RepoTags') or []:
            if re.fullmatch(r'programbench-compiled/[a-z0-9_.-]+:[0-9a-f]{12}', ref):
                removed.append([ref, remove_ref(ref, image)])
    return removed


def reclaim(folder, record, now):
    """Called only while the task lock is held. Failed deletes remain retryable."""
    record['leases'] = {k: expiry for k, expiry in record['leases'].items() if expiry > now}
    if record['leases']:
        return {'state': 'retained', 'expires': max(record['leases'].values())}
    result = {'state': 'released'}
    for owner in list(record['pending']):
        cleanup_ephemeral(owner)
        record['pending'].remove(owner)
    if record.get('tag'):
        result['sdk_tag'] = remove_ref(record['tag'], record['image_id'])
        record.pop('tag')
    if record.get('owned'):
        result['image'] = remove_ref(record['ref'], record['image_id'], original=True)
        if result['image'] == 'in-use':
            result['state'] = 'retry'
    else:
        result['image'] = 'preserved'
    cache = folder / 'cache'
    if cache.exists():
        result['cache_bytes'] = sum(p.stat().st_size for p in cache.rglob('*') if p.is_file())
        shutil.rmtree(cache)
    return result


def finish(folder, record, now):
    path = folder / 'state.json'
    write(path, record)
    try:
        result = reclaim(folder, record, now)
    except ERRORS as error:
        result = {'state': 'retry', 'error': type(error).__name__}
    if result['state'] == 'released':
        path.unlink(missing_ok=True)
    else:
        write(path, record)
    write(folder / 'last-cleanup.json', {'time': now, **result})
    return result


def sweep(data, now=None):
    root = engine_root(data)
    for path in root.glob('*/state.json'):
        try:
            with locked(path.parent, wait=False) as acquired:
                if not acquired or not path.exists():
                    continue
                record = json.loads(path.read_text())
                current = time.time() if now is None else now
                if not record['leases'] or min(record['leases'].values()) <= current:
                    finish(path.parent, record, current)
        except ERRORS as error:
            print('Resource sweep deferred:', type(error).__name__, flush=True)


def janitor(data):
    while True:
        try:
            sweep(data)
        except ERRORS as error:
            print('Resource sweep unavailable:', type(error).__name__, flush=True)
        time.sleep(60)


def all_pass(summary):
    return (summary.get('kind') == 'programbench_evaluation' and summary.get('status') == 'scored'
            and summary.get('fully_resolved') is True and summary.get('total', 0) > 0
            and summary['total'] == summary.get('observed') == summary.get('passed')
            and not any(summary.get(k) for k in ('missing', 'extra', 'duplicates', 'warnings',
                                                 'branch_errors', 'error_code', 'failed_tests')))


class Resources:
    def __init__(self, data, task, candidate_image, out):
        self.data, self.task, self.out = data, task, out
        self.ref = official_ref(task, data, candidate_image=candidate_image)
        self.folder = engine_root(data) / key(self.ref)
        self.cache = self.folder / 'cache'
        self.owner = uuid.uuid4().hex
        self.summary = {}
        self.audit = {'task': task, 'ref': self.ref, 'owner': self.owner, 'release': LOCK}
        self.client = key('/'.join(out.parent.parts[-2:]))  # repository ID + Issue/PR number
        self.ttl = retention()

    def persist(self):
        write(self.folder / 'state.json', self.record)
        write(self.out / 'resources.json', self.audit)

    def prepare_image(self):
        record = self.record
        image = inspect_image(self.ref)
        if image is None:
            previous = set(docker('image', 'ls', '-aq', '--no-trunc').decode().split())
            docker('pull', '--platform', 'linux/amd64', self.ref, timeout=1800)
            image = inspect_image(self.ref)
            if not image:
                raise ValueError('Official image is unavailable after download.')
            # Only claim a new local image ID and its exact requested reference.
            record['owned'] = image['Id'] not in previous
            self.audit['pulled'] = True
        elif image['Id'] != record.get('image_id'):
            record['owned'] = False
        if record.get('tag') and record['image_id'] != image['Id']:
            remove_ref(record['tag'], record['image_id'])
            record.pop('tag')
        record['image_id'] = image['Id']
        self.audit.update(image_id=image['Id'], digests=image.get('RepoDigests'), owned=record['owned'])
        self.persist()

    def sdk_tag(self):
        if self.record.get('tag'):
            image = inspect_image(self.record['tag'])
            if image and image['Id'] == self.record['image_id']:
                return self.record['tag']
        tag = 'verification-sdk:ve-' + uuid.uuid4().hex
        if inspect_image(tag):
            raise ValueError('SDK tag is already in use.')
        self.record['tag'] = tag
        self.persist()
        docker('tag', self.record['image_id'], tag)
        return tag

    @contextmanager
    def lease(self):
        with locked(self.folder):
            path = self.folder / 'state.json'
            self.record = (json.loads(path.read_text()) if path.is_file()
                           else {'ref': self.ref, 'leases': {}, 'pending': [], 'owned': False})
            if self.record['ref'] != self.ref:
                raise ValueError('Resource identity mismatch.')
            self.record['leases'][self.client] = time.time() + self.ttl
            self.audit.update(ttl_seconds=self.ttl, pulled=False, engine=self.folder.parent.name)
            self.record['pending'].append(self.owner)
            self.persist()
            try:
                self.prepare_image()
                yield self
            finally:
                now = time.time()
                if all_pass(self.summary):
                    self.record['leases'].pop(self.client, None)
                else:
                    self.record['leases'][self.client] = now + self.ttl
                try:
                    self.audit['recovered'] = cleanup_ephemeral(self.owner)
                    self.record['pending'].remove(self.owner)
                except ERRORS as error:
                    self.audit['pending'] = type(error).__name__
                self.audit['sdk_tag'] = self.record.get('tag')
                self.audit['cleanup'] = finish(self.folder, self.record, now)
                write(self.out / 'resources.json', self.audit)
