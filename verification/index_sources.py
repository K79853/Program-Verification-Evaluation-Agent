"""Rebuild the offline fingerprint index from pinned GitHub source archives."""
import argparse
import json
from pathlib import Path
import tarfile

from .candidate import fingerprint
from .catalog import ROOT, official_instances
from .source import MAX_CHECKOUT_COMPRESSED


def build_index(archives, instances):
    result = {}
    seen = {}
    for task, instance in sorted(instances.items()):
        path = archives / (task + '.tgz')
        if path.stat().st_size > MAX_CHECKOUT_COMPRESSED:
            raise ValueError(f'{task}: reference archive exceeds checkout limit')
        # Git embeds the complete original revision in the global pax header.
        with tarfile.open(path, 'r:gz') as archive:
            if archive.pax_headers.get('comment') != instance['commit']:
                raise ValueError(f'{task}: wrong source revision')
        digest = fingerprint(path.read_bytes())
        if digest in seen:
            raise ValueError(f'{task} and {seen[digest]} have identical source trees')
        seen[digest] = task
        result[task] = {'commit': instance['commit'], 'sha256': digest}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archives', type=Path, help='Directory containing <instance_id>.tgz files')
    args = parser.parse_args()
    entries = build_index(args.archives, official_instances())
    target = ROOT / 'manifests/source-trees.json'
    target.write_text(json.dumps(entries, indent=2, sort_keys=True) + '\n')
    print(f'Indexed {len(entries)} ProgramBench source trees.')


if __name__ == '__main__':
    main()
