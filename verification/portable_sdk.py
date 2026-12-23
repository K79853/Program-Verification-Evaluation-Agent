"""ProgramBench 1.2.5 execution interface over disposable Linux disks."""
from pathlib import Path
import json
import shlex
from .portable import Guest, DEFAULT_PATH


class LinuxJob:
    network = 'uml-public-http'
    gateway = '127.0.0.1'
    go_cache_tasks = ()
    # UML schedules one virtual CPU. Concurrent tmux workers can exhaust
    # the official five-second case budget and crash pytest-xdist.
    pytest_workers = 1

    def __init__(self, data, pin, constraints):
        record = json.loads((Path(data) / 'image.json').read_text())
        if record['ref'] != pin:
            raise ValueError('Official image changed before evaluation.')
        self.image = record['config']
        self.ref = pin
        self.disk = Path(data) / 'official.ext4'
        self.snapshot = None
        self.env = dict(row.split('=', 1) for row in record['env'])
        self.env.update(HOME='/home/agent', USER='agent', LOGNAME='agent', PIP_NO_INDEX='0',
                        PIP_CONFIG_FILE='/dev/null', PIP_DISABLE_PIP_VERSION_CHECK='1',
                        PIP_EXTRA_INDEX_URL='', PIP_RETRIES='2', PIP_DEFAULT_TIMEOUT='15',
                        PATH='/home/agent/.local/bin:' + self.env.get('PATH', DEFAULT_PATH))
        self.constraints = constraints.encode()

    def index(self, code, package, indexes):
        with Guest(self.disk, env=self.env) as guest:
            result = guest.run(['python3', '-c', code, package, *indexes], timeout=100)
            result.check_returncode()
            values = json.loads(result.stdout)
        # A successful mirror probe skips PyPI, so the origin key may be absent.
        ok = {i: values[i] for i in indexes if isinstance(values.get(i), (float, int))}
        if not ok:
            raise ValueError('无法在隔离环境中通过 HTTPS 获取锁定的评测依赖。')
        selected = min(ok, key=lambda url: (url == indexes[-1], ok[url]))
        self.env['PIP_INDEX_URL'] = selected
        return selected, values

    def environment(self, image, serial):
        if self.snapshot is not None and image != self.snapshot:
            raise ValueError('Wrong ProgramBench compile snapshot')
        return Environment(self, serial)

    def remove(self, name, **kwargs):
        if name == self.snapshot:
            self.disk.unlink(missing_ok=True)
            self.snapshot = None


class Environment:
    def __init__(self, job, serial):
        self.job = job
        branch = job.snapshot is not None
        env = {**job.env, 'PYTEST_ADDOPTS': '--max-worker-restart=4',
               'PYTEST_XDIST_AUTO_NUM_WORKERS': str(1 if serial else job.pytest_workers)}
        if branch:
            # PYTEST_XDIST_AUTO_NUM_WORKERS only affects "-n auto". Some official
            # runners pass a fixed "-n 16" on our single-vCPU guest.
            env['PYTEST_ADDOPTS'] += ' --maxprocesses=' + env['PYTEST_XDIST_AUTO_NUM_WORKERS']
            env['PIP_CONSTRAINT'] = '/opt/ve-pip-constraints.txt'
        self.guest = Guest(job.disk, snapshot=branch, env=env)
        self.guest.__enter__()
        try:
            self.guest.run(['sh', '-ec', 'cat > /opt/ve-pip-constraints.txt'],
                           input=job.constraints).check_returncode()
        except BaseException:
            self.cleanup()
            raise

    def execute(self, command, timeout):
        p = self.guest.run(['bash', '-c', command], merged=True, timeout=timeout)
        return dict(returncode=p.returncode, output=p.stdout.decode(errors='replace'), exception_info='')

    def copy_in_tar(self, path, directory):
        self.guest.run(['tar', '-xzf', '-', '-C', directory], input=Path(path).read_bytes(),
                       timeout=300).check_returncode()

    def copy_in(self, path, target):
        self.guest.run(['sh', '-ec', 'cat > ' + shlex.quote(target)], input=Path(path).read_bytes()).check_returncode()

    def commit(self, image):
        self.guest.halt()
        self.job.snapshot = image

    def cleanup(self):
        self.guest.close()
