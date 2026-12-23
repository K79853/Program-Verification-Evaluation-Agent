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


def setting(name, default):
    try:
        return max(0, int(os.getenv('VE_EVALUATE_CACHE_' + name, default)))
    except ValueError:
        return 0


def settle(job, record, audit):
    """One lease per repository, discussion and task. Never extend it for infrastructure errors."""
    now = time.time()
    summary = job.summary
    owner = key(f'{job.out.parents[1].name}/{job.out.parent.name}/{job.task}')
    ttl = setting('TTL', 3600)
    passed = all_pass(summary)
    audit.update(ttl_seconds=ttl, all_pass=passed)
    failed = summary.get('status') == 'scored' and 0 <= summary.get('passed', 0) < summary.get('total', 0)
    if not ttl or passed:
        record['leases'].pop(owner, None)
    elif (summary.get('kind') == 'programbench_evaluation' and '@sha256:' in job.ref
          and (failed or summary.get('error_code') == 'compile_failed')):
        record['leases'][owner] = now + ttl
        record['used'] = now
    return finish(job.folder, record, now)


def reclaim(folder, record, now):
    """The exclusive lock covers temporary resources even while a lease is retained."""
    result = {'state': 'released'}
    for owner in list(record['pending']):
        cleanup_ephemeral(owner)
        record['pending'].remove(owner)
    if record.get('tag'):
        result['sdk_tag'] = remove_ref(record['tag'], record['image_id'])
        record.pop('tag')
    cache = folder / 'cache'
    record['leases'] = {k: end for k, end in record['leases'].items() if end > now}
    if record['leases'] and setting('TTL', 3600):
        # Allow only controller-verified inputs. In particular never keep the writable guest disk.
        for path in cache.glob('*'):
            if path.name in ('metadata', 'blobs', 'official.sqfs', 'image.json') and not path.is_symlink():
                continue
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        size = sum(p.stat().st_size for p in cache.rglob('*') if p.is_file())
        record['bytes'] = size + record.get('image_bytes', 0)
        if record['bytes'] <= setting('MAX_BYTES', 8 << 30):
            return dict(result, state='retained', expires=max(record['leases'].values()), cache_bytes=record['bytes'])
    record['leases'].clear()
    if record.get('owned'):
        result['image'] = remove_ref(record['ref'], record['image_id'], original=True)
        if result['image'] == 'in-use':
            result['state'] = 'retry'
    else:
        result['image'] = 'preserved'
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
        record['dirty'] = True
        result = {'state': 'retry', 'error': type(error).__name__}
    if result['state'] == 'released':
        path.unlink(missing_ok=True)
    else:
        write(path, record)
    return result


def sweep_root(root, now=None):
    """Expire abandoned jobs, then evict oldest idle entries within this engine's budget."""
    now = time.time() if now is None else now
    budget = setting('MAX_BYTES', 8 << 30)
    idle = []
    for path in root.glob('*/state.json'):
        try:
            with locked(path.parent, wait=False) as acquired:
                if not acquired or not path.exists():
                    continue
                record = json.loads(path.read_text())
                leases = record['leases']
                if (not leases or min(leases.values()) <= now or record['pending']
                        or record.get('dirty') or not setting('TTL', 3600)):
                    record.pop('dirty', None)
                    if finish(path.parent, record, now)['state'] != 'retained':
                        continue
                idle.append((record.get('used', 0), path, record))
                budget -= record.get('bytes', 0)
        except ERRORS as error:
            print('Resource sweep deferred:', type(error).__name__, flush=True)
    for _, path, record in sorted(idle):
        if budget >= 0:
            break
        try:
            with locked(path.parent, wait=False) as acquired:
                if acquired and path.exists() and json.loads(path.read_text()) == record:
                    record['leases'].clear()
                    if finish(path.parent, record, now)['state'] == 'released':
                        budget += record.get('bytes', 0)
        except ERRORS as error:
            print('Cache eviction deferred:', type(error).__name__, flush=True)


def sweep(data, now=None):
    sweep_root(engine_root(data), now)


def janitor(data):
    while True:
        try:
            from .portable_image import expire
            from .executor import backend
            expire(data)
            if backend() == 'docker':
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
        record['image_bytes'] = image.get('Size', 0) if record['owned'] else 0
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
        sweep_root(self.folder.parent)
        with locked(self.folder):
            path = self.folder / 'state.json'
            self.record = (json.loads(path.read_text()) if path.is_file()
                           else {'ref': self.ref, 'leases': {}, 'pending': [], 'owned': False})
            if self.record['ref'] != self.ref:
                raise ValueError('Resource identity mismatch.')
            self.audit.update(pulled=False, engine=self.folder.parent.name)
            self.record['pending'].append(self.owner)
            self.persist()
            try:
                self.prepare_image()
                yield self
            finally:
                self.audit['sdk_tag'] = self.record.get('tag')
                self.audit['cleanup'] = settle(self, self.record, self.audit)
                write(self.out / 'resources.json', self.audit)
        sweep_root(self.folder.parent)
