"""Repository attachments replace the event directory after delivery."""
from hashlib import sha256
import io
import json
import re
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from .catalog import digest

SUITE = ('plan.json', 'summary.json', 'suite.json', 'evaluation-spec.json', 'reply.json')
LIMIT = 16 << 20
MARKER = re.compile(r'<!-- evaluate-suite:v1 (\d+) ([a-f0-9]{64}) -->')


def package(out):
    """Only publish known report files, never the scratch directory or credentials."""
    plan = out / 'plan.json'
    action = json.loads(plan.read_text()).get('action') if plan.is_file() else None
    if action == 'evaluate':
        return None
    target = out / 'evaluation-evidence.zip'
    if target.is_file():
        return target
    if not any((out / name).is_file() for name in ('summary.json', 'resources.json')):
        return None
    pending = target.with_suffix('.tmp')
    with ZipFile(pending, 'w', compression=ZIP_DEFLATED) as archive:
        for name in (*SUITE, 'report.md', 'resources.json'):
            path = out / name
            if path.is_file() and not path.is_symlink():
                archive.write(path, name)
        if action == 'pack' and (out / 'submission.tar.gz').is_file():
            archive.write(out / 'submission.tar.gz', 'submission.tar.gz')
    pending.replace(target)
    return target


def suite_marker(out, event_id, report):
    if report.get('kind') == 'repository_campaign' and report.get('status') == 'admitted':
        return f"\n\n<!-- evaluate-suite:v1 {event_id} {digest(out / 'evaluation-evidence.zip')} -->"
    return ''


def restore(repo, issue, username, folder, event_id, requested):
    """Trust only the scoped bot's digest in this discussion. Never extract paths."""
    if not username:
        return None
    latest = None
    page = 1
    while True:
        rows = repo.api(f'/issues/{issue}/comments?limit=50&page={page}')
        for row in rows:
            if (row.get('user') or {}).get('login', '').casefold() != username.casefold():
                continue
            lines = (row.get('body') or '').splitlines()
            for line in lines:
                match = MARKER.fullmatch(line)
                if not match:
                    continue
                number = int(match[1])
                if (0 < number < event_id and (requested is None or requested == number)
                        and f'<!-- evaluate-agent:event:{number} -->' in lines
                        and (latest is None or latest[0] < number)):
                    latest = (number, int(row['id']), match[2])
        if len(rows) < 50:
            break
        page += 1
    if not latest:
        return None
    number, comment, expected = latest
    raw = repo.evidence(comment, LIMIT)
    if sha256(raw).hexdigest() != expected:
        raise ValueError('历史评测证据校验失败。')
    try:
        with ZipFile(io.BytesIO(raw)) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > LIMIT:
                raise ValueError('历史套件超出大小限制。')
            files = {name: archive.read(name) for name in SUITE}
    except (BadZipFile, KeyError) as exc:
        raise ValueError('历史评测附件不完整。') from exc
    reply = json.loads(files['reply.json'])
    if (reply.get('status') != 'admitted' or reply.get('kind') != 'repository_campaign'
            or reply.get('run') != f'run-{number}'):
        raise ValueError('历史套件与本次工单不匹配。')
    prior = folder / f'run-{number}'
    prior.mkdir(mode=0o700)
    for name, data in files.items():
        (prior / name).write_bytes(data)
    return prior
