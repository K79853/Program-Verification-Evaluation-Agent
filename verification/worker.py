"""ProgramBench subprocess. Its environment excludes model and DevStar credentials."""
import json
from pathlib import Path
import sys

from .catalog import ROOT
from .docker_io import docker, isolated_fixture
from .network import job_egress
from .official import evaluate


def main():
    out = Path(sys.argv[1])
    job = json.loads((out / 'job.json').read_text())
    lines = (ROOT / 'requirements-eval.lock.txt').read_text().splitlines()
    constraints = '\n'.join(line.split()[0] for line in lines if line.strip() and not line.lstrip().startswith('#')) + '\n'
    if job.get('executor') == 'uml':
        from .portable_sdk import LinuxJob
        job_env = LinuxJob(job['data'], job['task_image'], constraints)
        evaluate(job['task'], job['archive'], job['data'], out, reference=job['source'], egress=job_env,
                 candidate_image=job['task_image'], owner=job['owner'])
        return
    with job_egress(docker, owner=job['owner'], constraints=constraints, go_cache_tasks=('kisielk__errcheck.dacab89',)) as egress:
        fixture = None if egress else isolated_fixture(job['data'], job['task'])
        evaluate(job['task'], job['archive'], job['data'], out, reference=job['source'], fixture=fixture, egress=egress,
                 candidate_image=job.get('task_image'), owner=job['owner'], sdk_tag=job['sdk_tag'])


if __name__ == '__main__':
    main()
