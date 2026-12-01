"""Official tasks are defined by the intersection of the package and test snapshot."""
from functools import lru_cache
import hashlib
from importlib.metadata import version
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
LOCK = json.loads((ROOT / 'manifests/programbench.json').read_text())
TASKS = {item['id']: item for item in LOCK['tasks']}


def digest(path):
    with Path(path).open('rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


@lru_cache(maxsize=1)
def official_instances():
    from programbench.utils.load_data import load_all_instances

    if version('programbench') != LOCK['programbench_version']:
        raise ValueError('Install the pinned ProgramBench version in requirements.txt.')
    return {item['instance_id']: item for item in load_all_instances() if item['instance_id'] in TASKS}


def lookup(task_id):
    from programbench.utils.load_data import get_active_branches, get_ignored_tests

    if task_id not in TASKS:
        raise ValueError('Unknown official task. Use /catalog to find the full instance ID.')
    entry = TASKS[task_id]
    instance = official_instances()[task_id]
    branches = get_active_branches(instance)
    ignored = get_ignored_tests(instance)
    expected = {f'{b}/{n}' for b in branches for n in instance['branches'][b]['tests']} - ignored
    if set(branches) != set(entry['branches']) or len(expected) != entry['tests']:
        raise ValueError('Installed task metadata differs from the verified catalog.')
    return entry, instance, expected


def test_blobs(data_dir, task_id):
    path = Path(data_dir) / 'blobs' / task_id
    for branch, expected in TASKS[task_id]['branches'].items():
        f = path / 'tests' / (branch + '.tar.gz')
        if not f.is_file():
            raise ValueError(f'Missing test bundle {task_id}/{branch}. Prepare the task on the host first.')
        if f.stat().st_size != expected['size'] or digest(f) != expected['sha256']:
            raise ValueError(f'Official test bundle failed checksum: {branch}')
    return path


def prepare_blobs(data_dir, task_id, cache_only=False):
    from huggingface_hub import hf_hub_download

    entry, _, _ = lookup(task_id)
    folder = Path(data_dir) / 'blobs' / task_id / 'tests'
    folder.mkdir(parents=True, exist_ok=True)
    for branch, expected in entry['branches'].items():
        f = folder / (branch + '.tar.gz')
        if f.is_file() and f.stat().st_size == expected['size'] and digest(f) == expected['sha256']:
            continue
        source = Path(hf_hub_download(repo_id=LOCK['test_repository'], repo_type='dataset',
            revision=LOCK['test_revision'], filename=f'{task_id}/tests/{f.name}',
            local_files_only=cache_only, token=False))
        if source.stat().st_size != expected['size'] or digest(source) != expected['sha256']:
            raise ValueError(f'Official download failed checksum: {task_id}/{branch}')
        with TemporaryDirectory(dir=folder) as staging:
            temp = Path(staging) / f.name
            shutil.copyfile(source, temp)
            temp.replace(f)
    return test_blobs(data_dir, task_id)
