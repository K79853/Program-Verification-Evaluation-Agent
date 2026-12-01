"""Prepare reusable task resources before isolated builds and evaluations."""
from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from .catalog import ROOT, digest, lookup, prepare_blobs
from .docker_io import docker, image_info, official_image, official_ref


@contextmanager
def resource_lock(data_dir, name):
    folder = Path(data_dir) / '.locks'
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / (name + '.lock')).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def ensure_image(reference, *, cache_only=False):
    try:
        return image_info(reference)
    except ValueError:
        if cache_only:
            raise
        docker('pull', reference, timeout=1800)
        return image_info(reference)


def prepare_wheels(data_dir, *, cache_only=False):
    lock = ROOT / 'requirements-eval.lock.txt'
    expected = set(re.findall(r'sha256:([0-9a-f]{64})', lock.read_text()))
    destination = Path(data_dir) / 'wheels' / digest(lock)
    with resource_lock(data_dir, 'official-wheels'):
        if destination.is_dir() and {digest(p) for p in destination.glob('*.whl')} == expected:
            return destination
        if cache_only:
            raise ValueError('Missing or invalid evaluator dependency cache.')
        destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=destination.parent) as temporary:
            staging = Path(temporary) / 'download'
            subprocess.run([sys.executable, '-m', 'pip', 'download', '--disable-pip-version-check',
                            '--only-binary=:all:', '--require-hashes', '--no-deps',
                            '-r', str(lock), '--dest', str(staging)],
                           check=True, capture_output=True, timeout=600)
            if {digest(p) for p in staging.glob('*.whl')} != expected:
                raise ValueError('Downloaded evaluator dependencies failed checksum validation.')
            # Publication is atomic. Only an invalid version-specific cache is replaced.
            if destination.exists():
                destination.rename(Path(temporary) / 'invalid')
            staging.rename(destination)
    return destination


def prepare_official(task, data_dir, notify=lambda phase: None, *, cache_only=False):
    lookup(task)
    with resource_lock(data_dir, task):
        notify('preparing_task_image')
        try:
            official_image(task, data_dir)
        except ValueError:
            if cache_only:
                raise
            docker('pull', '--platform', 'linux/amd64', official_ref(task, data_dir), timeout=1800)
            official_image(task, data_dir)
        notify('preparing_test_resources')
        prepare_blobs(data_dir, task, cache_only=cache_only)
    notify('preparing_evaluator_dependencies')
    prepare_wheels(data_dir, cache_only=cache_only)
    ensure_image(os.getenv('VE_REPO_IMAGE', 'python:3.12-slim'), cache_only=cache_only)


def native_image(recipe, *, files=()):
    configured = os.getenv('VE_NATIVE_BUILD_IMAGE')
    if configured:
        return ensure_image(configured)['Id']
    target = {'go-module': 'go', 'cargo-bin': 'rust'}.get(recipe['kind'], 'native')
    if recipe['kind'] == 'compile-script':
        if 'go.mod' in files:
            target = 'go'
        elif 'Cargo.toml' in files:
            target = 'rust'
    dockerfile = ROOT / '.devstar' / 'Dockerfile.native'
    identity = hashlib.sha256(dockerfile.read_bytes()).hexdigest()[:16]
    reference = f'program-verification-native:{target}-{identity}'
    try:
        return image_info(reference)['Id']
    except ValueError:
        docker('build', '--file', dockerfile, '--target', target, '--tag', reference, ROOT, timeout=1800)
        return image_info(reference)['Id']
