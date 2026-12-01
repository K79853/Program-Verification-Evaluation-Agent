"""Generate CLI compression workflows from the program's documented capabilities."""
import gzip
import io
from itertools import zip_longest
import re
import zipfile
import zlib

from .repository_inputs import encoded


def stream_decoder(help_text):
    options = []
    for line in help_text.splitlines():
        match = re.match(r'^\s*(--[a-z][\w-]*|-[a-zA-Z])(?=$|[\s,:=])', line)
        if match:
            options.append((match[1], line))
    decode = next((flag for flag, line in options
                   if re.search(r'\b(?:decompress|uncompress)\w*\b', line, re.I)), None)
    stdout = next((flag for flag, line in options
                   if flag != decode and re.search(r'\b(?:stdout|standard output)\b', line, re.I)), None)
    return [decode, stdout] if decode and stdout else []


def inferred_roundtrips(rows, decoder, turn):
    if not decoder:
        return []
    eligible = []
    for row in rows:
        case, expected = row['input'], row['expected']
        if (row.get('provenance', {}).get('file_observation') != 'discovered'
                or len(case['files']) != 1 or len(case.get('steps', [])) != 1):
            continue
        [source] = case['files']
        [operation] = case['steps']
        [outcome] = expected['steps']
        if outcome['exit'] or not any(arg.removeprefix('./') == source for arg in operation['argv']):
            continue
        created = [path for path, state in outcome['files'].items() if path != source and state.startswith('sha256:')]
        if len(created) != 1:
            continue
        [artifact] = created
        eligible.append({'name': f'Recover original after {case["name"][:65]}', 'category': 'codec round trip',
                         'files': case['files'], 'steps': [operation, {'argv': [*decoder, './' + artifact]}],
                         'watch': {source: 'content', artifact: 'presence'},
                         '_provenance': {'kind': 'generated', 'input_family': 'codec round trip',
                                         'derived_from': row['id'], 'roundtrip_source': source}})
    offset = (turn * 6) % len(eligible) if eligible else 0
    return (eligible[offset:] + eligible[:offset])[:6]


def compression_examples(docs, help_text):
    documentation = '\n'.join([*docs.values(), help_text]).replace(r'\-', '-')
    declared = set(re.findall(r'(?<![\w-])--[A-Za-z][\w-]*|(?<![\w-])-\d+(?!\w)', documentation))
    if not {'--decompress', '--stdout', '--test'} <= declared or not re.search(r'\bgzip\b', documentation, re.I):
        return []
    payload = b'first line\nparallel compression payload, ' * 6 + bytes(range(32, 127)) + b'\n'
    plain = 'payload.txt'
    original = {plain: encoded(payload)}
    groups = {'file lifecycle': [], 'compression mode': [], 'stream integrity': [], 'archive input': []}

    def workflow(group, name, operations, fixtures, watch=None):
        groups[group].append({'name': name, 'category': group, 'steps': [{'argv': args} for args in operations],
                              'files': fixtures, 'watch': watch or {}})

    def one_shot(group, name, arguments, stdin):
        groups[group].append({'name': name, 'category': group, 'argv': arguments, 'stdin': encoded(stdin)})

    for flag, suffix in (('', '.gz'), ('--zlib', '.zz'), ('--zip', '.zip')):
        if flag and flag not in declared:
            continue
        compressed = plain + suffix
        options = [flag] if flag else []
        watch = {plain: 'content', compressed: 'presence'}
        workflow('file lifecycle', f'{suffix} compress, check and restore',
                 [[*options, plain], ['--test', compressed], ['--decompress', compressed]], original, watch)
        if '--keep' in declared:
            workflow('file lifecycle', f'{suffix} keep source then decode',
                     [['--keep', *options, plain], ['--test', compressed],
                      ['--decompress', '--stdout', compressed]], original, watch)
    gzip_name = plain + '.gz'
    if '--force' in declared:
        collision = {**original, gzip_name: 'existing output\n'}
        observe = {plain: 'presence', gzip_name: 'presence'}
        workflow('file lifecycle', 'existing archive then forced replacement',
                 [[plain], ['--force', plain], ['--decompress', '--stdout', gzip_name]], collision, observe)
    if '--recursive' in declared and '--keep' in declared:
        tree = {'input/a.txt': 'one\n', 'input/sub/b.txt': 'two\n'}
        workflow('file lifecycle', 'compress a directory tree with keep and restore stdout',
                 [['--recursive', '--keep', 'input'], ['--decompress', '--stdout', 'input/sub/b.txt.gz']],
                 tree, {'input/a.txt.gz': 'presence', 'input/sub/b.txt.gz': 'presence', 'input/sub/b.txt': 'content'})

    controls = [[level] for level in ('-0', '-1', '-6', '-9') if level in declared]
    controls += [[flag] for flag in ('--rsyncable', '--independent', '--huffman', '--rle') if flag in declared]
    if '--processes' in declared:
        controls += [['--processes', '1'], ['--processes', '2']]
    if '--blocksize' in declared:
        controls += [['--blocksize', '32'], ['--blocksize', '128']]
    if '-11' in declared:
        tuning = ['--iterations', '2'] if '--iterations' in declared else []
        controls += [['-11', *tuning]]
        controls += [['-11', *tuning, flag] for flag in ('--first', '--oneblock') if flag in declared]
        if '--maxsplits' in declared:
            controls.append(['-11', *tuning, '--maxsplits', '2'])
    for mode in controls:
        workflow('compression mode', 'roundtrip ' + ' '.join(mode),
                 [[*mode, plain], ['--decompress', '--stdout', gzip_name]], original,
                 {plain: 'presence', gzip_name: 'presence'})

    gzip_stream = gzip.compress(payload, mtime=0)
    named = io.BytesIO()
    with gzip.GzipFile(filename='source.txt', mode='wb', fileobj=named, mtime=946684800) as stream:
        stream.write(payload)
    crc = bytearray(gzip_stream)
    crc[-8] ^= 1
    samples = [('gzip', gzip_stream), ('named gzip', named.getvalue()),
               ('zlib', zlib.compress(payload) if '--zlib' in declared else None),
               ('concatenated gzip members', gzip_stream + gzip.compress(b'second member\n', mtime=0)),
               ('checksum mismatch', bytes(crc)), ('truncated stream', gzip_stream[:-4])]
    if '--zip' in declared:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr(zipfile.ZipInfo('payload.txt'), payload, compress_type=zipfile.ZIP_DEFLATED)
        samples.append(('zip member', archive.getvalue()))
    for name, blob in samples:
        if blob is None:
            continue
        one_shot('stream integrity', 'decode ' + name, ['--decompress', '--stdout'], blob)
        one_shot('stream integrity', 'check ' + name, ['--test'], blob)
        if '--list' in declared:
            workflow('archive input', 'list then decode ' + name,
                     [['--list', 'input.gz'], ['--decompress', '--stdout', 'input.gz']],
                     {'input.gz': encoded(blob)})
    return [case for batch in zip_longest(*groups.values()) for case in batch if case is not None]
