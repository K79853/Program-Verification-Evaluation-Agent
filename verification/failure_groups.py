"""Group scored failures by observed symptoms, never by a predicted root cause."""
from collections import defaultdict, deque
import re


BATCH_SIZE = 20
MAX_BATCHES = 3
MISSING = re.compile(r"""\b(?:No module named|Cannot find module) ['"]([\w./@-]+)['"]""")
PANIC = re.compile(r'(?i)\b(?:panicked at|segmentation fault|fatal error:|stack overflow)\b.*')
TIMEOUT = re.compile(r'(?i)failed: timeout|timed out after|timeoutexpired')
MEASUREMENT = re.compile(r'(.{0,128}?)\b(\d{1,16}(?:\.\d{1,8})?) ((?:[KMGTPE]i?)?B|ms|s|ns|µs|%)([^\w.]*)')
UNITS = {'B': 1, 'ms': 1e-3, 's': 1, 'ns': 1e-9, 'µs': 1e-6, '%': 1}
for power, prefix in enumerate('KMGTPE', 1):
    UNITS[prefix+'B'] = 1000**power
    UNITS[prefix+'iB'] = 1024**power


def measurement_diff(left, right):
    # A single measured field changed. Keep unit transitions and direction distinct.
    a, b = MEASUREMENT.fullmatch(left), MEASUREMENT.fullmatch(right)
    if not a or not b or a[1] != b[1] or a[4] != b[4]:
        return None
    x, y = float(a[2]) * UNITS[a[3]], float(b[2]) * UNITS[b[3]]
    if x == y:
        return None
    return a[3], b[3], x < y


def signature(case, detail):
    """Preserve expected/actual direction. A shared exit code alone is weak evidence."""
    name = case['id'].partition('/')[2].partition('[')[0]
    module = name.rpartition('.')[0]
    lines = [s[1:].strip() for s in detail.splitlines() if re.match(r'^E\s+', s) and s[1:].strip()]
    evidence = '\n'.join(lines) or case['message'].strip()
    if not evidence:
        return 'unknown', case['id']
    if match := MISSING.search(evidence):
        return 'module', match[1]
    if match := PANIC.search(evidence):
        return 'crash', match[0][:180]
    if TIMEOUT.search(evidence):
        return 'timeout', name
    first = evidence.splitlines()[0].removeprefix('AssertionError: ')
    # Exact stderr is useful for subprocess failures. Keep differing expected diagnostics apart.
    stderr = re.search(r"""stderr=b?(['"])(.+?)\1\)""", evidence)
    exit_check = re.search(r'(?m)^(?:AssertionError: )?(assert -?\d+ [!=]= -?\d+)$', evidence)
    if stderr and exit_check:
        return 'stderr', exit_check[1], stderr[2]
    minus = next((s[2:] for s in lines if s.startswith('- ')), '')
    plus = next((s[2:] for s in lines if s.startswith('+ ') and 'where ' not in s), '')
    if minus and plus:
        if measure := measurement_diff(minus, plus):
            return 'measurement', module, measure
        return 'diff', minus, plus
    if re.fullmatch(r'assert (?:-?\d+ [!=]= -?\d+|True|False)', first):
        return 'scalar', name or case['id'], first
    # A truncated diff may have the same prefix and suffix in unrelated features.
    return 'message', module, first


def group_cases(cases, details):
    by_key = defaultdict(list)
    for case in cases:
        key = signature(case, details.get(case['id'], ''))
        by_key[case['status'], key].append(case)
    # Keep high impact groups at the front, then alternate features for smaller ones.
    frequent, queues = [], defaultdict(deque)
    for (_, key), members in by_key.items():
        if len(members) >= 3 or key[0] in ('module', 'timeout', 'crash'):
            frequent.append(members)
        else:
            module = members[0]['id'].partition('/')[2].partition('[')[0].rpartition('.')[0]
            queues[module].append(members)
    groups = sorted(frequent, key=len, reverse=True)
    pending = deque(queues.values())
    while pending:
        q = pending.popleft()
        groups.append(q.popleft())
        if q:
            pending.append(q)
    return groups


def plan_batches(groups):
    """Give every selected group a slot before adding examples. Never split a group."""
    count = min(MAX_BATCHES, (len(groups) + BATCH_SIZE - 1) // BATCH_SIZE)
    for start in range(0, count * BATCH_SIZE, BATCH_SIZE):
        chunk = groups[start:start + BATCH_SIZE]
        picks = [[group[0]] for group in chunk]
        space = BATCH_SIZE - len(chunk)
        for minimum in (5, 30):
            for group, selected in zip(chunk, picks):
                if len(group) < minimum or not space:
                    continue
                # Prefer another test function, then a distinct parameter variant.
                names = {c['id'].partition('[')[0] for c in selected}
                extra = next((c for c in reversed(group) if c['id'].partition('[')[0] not in names),
                             group[len(group)//2])
                if extra in selected:
                    extra = next(c for c in group if c not in selected)
                selected.append(extra)
                space -= 1
        rows = []
        for offset, (group, selected) in enumerate(zip(chunk, picks), 1):
            for case in selected:
                rows.append(dict(number=len(rows)+1, id=case['id'], message=case['message'][:400],
                                 group_number=start+offset, group_size=len(group)))
        yield rows
