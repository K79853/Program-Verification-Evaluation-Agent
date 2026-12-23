"""Resolve SDK tasks lazily and cache checksums from a fixed official snapshot."""
from email.utils import parsedate_to_datetime
from functools import lru_cache
import math
import hashlib
from importlib.metadata import version
import json
from pathlib import Path
import re
import shutil
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from http.client import HTTPException
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
LOCK = json.loads((ROOT / 'manifests/programbench.json').read_text())


def digest(path):
    with Path(path).open('rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


@lru_cache(maxsize=1)
def official_instances():
    try:
        from programbench.utils.load_data import load_all_instances
    except ImportError:
        raise ValueError('Install requirements.txt to use ProgramBench tasks.') from None
    if version('programbench') != LOCK['programbench_version']:
        raise ValueError('Install the pinned ProgramBench version in requirements.txt.')
    # SDK distributions may include example records without a complete source revision.
    return {item['instance_id']: item for item in load_all_instances()
            if re.fullmatch(r'[0-9a-f]{40}', item.get('commit', '')) and item.get('branches')}


def has_task(task_id):
    return task_id in official_instances()


def lookup(task_id):
    if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+', task_id) or not has_task(task_id):
        raise ValueError('Unknown official task. Use /catalog to find the full instance ID.')
    instance = official_instances()[task_id]
    branches = {name: info for name, info in instance['branches'].items() if not info.get('ignored')}
    if not branches or any(not re.fullmatch(r'[0-9a-f]+', name) for name in branches):
        raise ValueError('Official task has no usable test branches.')
    ignored = {f"{branch}/{test['name']}" for branch, info in instance['branches'].items()
               for test in (info.get('ignored_tests') or [])}
    expected = {f'{branch}/{name}' for branch, info in branches.items() for name in info['tests']} - ignored
    if not expected:
        raise ValueError('Official task has no active tests.')
    entry = {'id': task_id, 'image': instance['image_name'], 'tests': len(expected), 'branches': list(branches)}
    return entry, instance, expected


def tasks():
    return {task_id: lookup(task_id)[0] for task_id in official_instances()}


def metadata_path(data_dir, task_id):
    return Path(data_dir) / 'metadata' / LOCK['programbench_version'] / LOCK['test_revision'] / (task_id + '.json')


def validate_metadata(record, entry):
    if (not isinstance(record, dict) or record.get('source') != LOCK or record.get('task') != entry
            or not isinstance(record.get('archives'), dict) or set(record['archives']) != set(entry['branches'])):
        raise ValueError('Cached task metadata differs from the pinned SDK or test snapshot. Run prepare again.')
    for archive in record['archives'].values():
        if not isinstance(archive, dict) or type(archive.get('size')) is not int or archive['size'] <= 0:
            raise ValueError('Invalid official archive metadata.')
        if set(archive) == {'size', 'sha256'}:
            value, length = archive['sha256'], 64
        elif set(archive) == {'size', 'git_blob_sha1'}:
            value, length = archive['git_blob_sha1'], 40
        else:
            raise ValueError('Missing official archive checksum.')
        if not isinstance(value, str) or not re.fullmatch(f'[0-9a-f]{{{length}}}', value):
            raise ValueError('Invalid official archive checksum.')
    return record


def metadata_pin(task_id):
    pins = json.loads((ROOT / 'manifests/test-metadata.json').read_text())
    return pins['sha256'].get(task_id) if pins['source'] == LOCK else None


HUB = 'https://huggingface.co'
MIRROR = 'https://hf-mirror.com'
MIRRORS = (MIRROR, 'https://alpha.hf-mirror.com', 'https://beta.hf-mirror.com')
SOURCES = (*MIRRORS, HUB)
HEADERS = {'User-Agent': 'DevStar-Evaluate-Agent/1'}


class SnapshotRedirect(HTTPRedirectHandler):
    """A mirror can send a 308 to the primary site. Try other mirrors first."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != 'https' or target.username is not None:
            raise HTTPError(req.full_url, 403, 'Unsafe redirect', headers, fp)
        if req.host != 'huggingface.co' and target.hostname == 'huggingface.co':
            raise HTTPError(req.full_url, code, 'Deferred origin redirect', headers, fp)
        # Large public artifacts may be delivered via a signed CDN URL.
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def urlopen(request, *, timeout):
    return build_opener(SnapshotRedirect()).open(request, timeout=timeout)


class SnapshotUnavailable(ValueError):
    """An official test dependency could not be verified. No score is available."""


BACKOFF = (5, 15, 30, 60)


def retry_after(headers):
    value = (headers or {}).get('Retry-After')
    if not value:
        return None
    try:
        if value.isascii() and value.isdigit():
            return int(value) if len(value) <= 9 else 10**9
        return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
    except (ValueError, TypeError, OverflowError, OSError):
        return None


class DownloadWindow:
    """Share backoff and per-host cooldowns across the files of one snapshot."""

    def __init__(self):
        self.wait_left = 120
        self.next_try = {}
        self.failures = {}
        self.preferred = None


def verified_fetch(endpoints, label, attempt, *, window=None):
    # Don't stall an available alternative while a rate-limited host cools down.
    window = window or DownloadWindow()
    pending = dict.fromkeys(endpoints, 0)
    if window.preferred in pending:
        pending = {window.preferred: 0, **pending}
    counts = pending.copy()
    while pending:
        now = time.monotonic()
        ready = [url for url in pending if window.next_try.get(url, 0) <= now]
        if not ready:
            wake = min(window.next_try[url] for url in pending)
            delay = math.ceil(wake - now)
            if delay > window.wait_left:
                break
            time.sleep(delay)
            window.wait_left -= delay
            ready = [url for url in pending if window.next_try[url] <= now + delay]
        for endpoint in ready:
            if endpoint not in pending:
                continue
            n = pending.pop(endpoint)
            counts[endpoint] += 1
            transient, hinted, limited = True, None, False
            try:
                result = attempt(endpoint)
                if endpoint in MIRRORS:
                    window.preferred = endpoint
                return result
            except HTTPError as exc:
                window.failures[endpoint] = f'HTTP {exc.code}'
                transient = exc.code in (408, 429) or 500 <= exc.code < 600
                hinted = retry_after(exc.headers)
                limited = exc.code == 429 and endpoint in MIRRORS
                exc.close()
            except (OSError, HTTPException, json.JSONDecodeError) as exc:
                window.failures[endpoint] = type(getattr(exc, 'reason', exc)).__name__
            except (ValueError, KeyError, TypeError, AttributeError):
                window.failures[endpoint] = 'manifest or checksum mismatch'
                transient = False
            if transient:
                delay = hinted if hinted is not None else BACKOFF[min(n, len(BACKOFF)-1)]
                window.next_try[endpoint] = time.monotonic() + delay
                if limited:
                    # Respect one cooldown across the mirror's subdomains.
                    for peer in MIRRORS:
                        if peer != endpoint:
                            pending.pop(peer, None)
                            window.failures[peer] = 'deferred after mirror HTTP 429'
                            window.next_try[peer] = max(window.next_try.get(peer, 0), window.next_try[endpoint])
                if n < len(BACKOFF):
                    pending[endpoint] = n + 1
    detail = ', '.join(f"{url.split('://')[-1]} {window.failures[url]} ({counts[url]} requests)"
                       for url in endpoints if counts[url] or url in pending)
    raise SnapshotUnavailable(f'Unable to verify {label} ({detail}).')


def pinned_metadata(task_id, entry, names, *, window=None):
    # Trust only digests captured from the pinned official SDK snapshot.
    pin = metadata_pin(task_id)
    if not pin:
        raise ValueError('No trusted snapshot digest for the mirror.')

    def attempt(endpoint):
        url = (f"{endpoint}/api/datasets/{LOCK['test_repository']}/tree/"
               f"{LOCK['test_revision']}/{task_id}/tests")
        with urlopen(Request(url, headers=HEADERS), timeout=6 if endpoint == HUB else 30) as response:
            files = {f['path']: f for f in json.load(response) if f.get('type') == 'file'}
        archives = {}
        # Match the official get_paths_info request order, not the listing order.
        for name, branch in names.items():
            item = files[name]
            checksum = {'sha256': item['lfs']['oid']} if item.get('lfs') else {'git_blob_sha1': item['oid']}
            archives[branch] = {'size': item['size'], **checksum}
        record = validate_metadata({'source': LOCK, 'task': entry, 'archives': archives}, entry)
        if hashlib.sha256((json.dumps(record, indent=2) + '\n').encode()).hexdigest() != pin:
            raise ValueError('Test metadata differs from the official snapshot.')
        return record

    return verified_fetch(SOURCES, 'pinned test metadata', attempt, window=window)


def fetch_archive(task_id, target, expected, endpoints, *, window=None):
    def attempt(endpoint):
        url = (f"{endpoint}/datasets/{LOCK['test_repository']}/resolve/"
               f"{LOCK['test_revision']}/{task_id}/tests/{target.name}")
        with TemporaryDirectory(dir=target.parent) as staging:
            temporary = Path(staging) / target.name
            with urlopen(Request(url, headers=HEADERS), timeout=12 if endpoint == HUB else 60) as response:
                with temporary.open('wb') as output:
                    remaining = expected['size']
                    while chunk := response.read(min(remaining + 1, 1024 * 1024)):
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise ValueError('Oversized archive.')
                        output.write(chunk)
                    if remaining:
                        raise HTTPException('Short read.')
            if not matches(temporary, expected):
                raise ValueError('Archive checksum mismatch.')
            temporary.replace(target)
            return endpoint

    return verified_fetch(endpoints, 'test archive: ' + target.name, attempt, window=window)


def task_metadata(data_dir, task_id, *, prepare=False, cache_only=False, seed=None, window=None):
    entry, _, _ = lookup(task_id)
    path = metadata_path(data_dir, task_id)
    if path.is_file() and not path.is_symlink():
        try:
            pin = metadata_pin(task_id)
            if pin and digest(path) != pin:
                raise ValueError('Invalid cached metadata digest.')
            return validate_metadata(json.loads(path.read_text()), entry)
        except (ValueError, TypeError, OSError):
            if not prepare or (cache_only and seed is None):
                raise ValueError('Invalid cached task metadata. Run online prepare again.') from None
    if prepare and seed is not None:
        # Only import externally stored manifests when this release pins their digest.
        if metadata_pin(task_id):
            try:
                record = task_metadata(seed, task_id)
            except (OSError, ValueError):
                pass
            else:
                return publish_metadata(path, record)
    if not prepare or cache_only:
        raise ValueError(f'Missing task metadata for {task_id}. Run online prepare once, then retry offline.')

    from huggingface_hub import HfApi, RepoFile

    names = {f'{task_id}/tests/{branch}.tar.gz': branch for branch in entry['branches']}
    if metadata_pin(task_id):
        return publish_metadata(path, pinned_metadata(task_id, entry, names, window=window))
    # Without a local pin only the authoritative API may establish the checksums.
    def official_listing(endpoint):
        try:
            return HfApi(endpoint=endpoint, token=False).get_paths_info(
                LOCK['test_repository'], list(names), repo_type='dataset', revision=LOCK['test_revision'])
        except Exception as exc:
            response = getattr(exc, 'response', None)
            if response is not None:
                raise HTTPError(endpoint, response.status_code, '', response.headers, None) from None
            raise OSError('Metadata request failed') from None

    files = verified_fetch((HUB,), 'official metadata', official_listing, window=window)
    archives = {}
    for file in files:
        if not isinstance(file, RepoFile) or file.path not in names:
            raise ValueError('Unexpected official archive metadata response.')
        checksum = {'sha256': file.lfs.sha256} if file.lfs else {'git_blob_sha1': file.blob_id}
        if file.lfs and file.lfs.size != file.size:
            raise ValueError('Official LFS archive size mismatch.')
        archives[names[file.path]] = {'size': file.size, **checksum}
    record = validate_metadata({'source': LOCK, 'task': entry, 'archives': archives}, entry)
    return publish_metadata(path, record)


def publish_metadata(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as staging:
        temporary = Path(staging) / path.name
        temporary.write_text(json.dumps(record, indent=2) + '\n')
        temporary.replace(path)
    return record


def matches(path, expected):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != expected['size']:
        return False
    if 'sha256' in expected:
        return digest(path) == expected['sha256']
    # Non-LFS objects use Git's blob checksum, including its size-prefixed header.
    value = hashlib.sha1(f"blob {expected['size']}\0".encode())
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest() == expected['git_blob_sha1']


def test_blobs(data_dir, task_id):
    record = task_metadata(data_dir, task_id)
    path = Path(data_dir) / 'blobs' / task_id
    for branch, expected in record['archives'].items():
        if not matches(path / 'tests' / (branch + '.tar.gz'), expected):
            raise ValueError(f'Missing or invalid official test bundle {task_id}/{branch}. Run prepare first.')
    return path


def import_blob(source, target, expected):
    # Copy instead of linking: releasing the writable task cache must not affect the seed.
    try:
        if not matches(source, expected):
            return False
        with TemporaryDirectory(dir=target.parent) as staging:
            temporary = Path(staging) / target.name
            shutil.copyfile(source, temporary)
            if not matches(temporary, expected):
                return False
            temporary.replace(target)
        return True
    except OSError:
        return False


def prepare_blobs(data_dir, task_id, cache_only=False, *, seed=None):
    window = DownloadWindow()
    record = task_metadata(data_dir, task_id, prepare=True, cache_only=cache_only, seed=seed, window=window)
    folder = Path(data_dir) / 'blobs' / task_id / 'tests'
    folder.mkdir(parents=True, exist_ok=True)
    for branch, expected in record['archives'].items():
        target = folder / (branch + '.tar.gz')
        if matches(target, expected):
            continue
        if seed is not None and import_blob(Path(seed) / target.relative_to(data_dir), target, expected):
            print(f'Reused verified snapshot file {target.name}', flush=True)
            continue
        if cache_only:
            raise ValueError(f'Missing or invalid official test bundle {task_id}/{branch}.')
        used = fetch_archive(task_id, target, expected, SOURCES, window=window)
        print(f'Verified {target.name} from {used}', flush=True)
    return test_blobs(data_dir, task_id)
