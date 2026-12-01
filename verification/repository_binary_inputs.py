"""Create small valid binary fixtures for ordinary format readers."""
import re
import struct
import tarfile
import zlib

from .repository_inputs import encoded
from .suites import MAX_BINARY_FIXTURE


def rgb_png(width, height, seed, *, alpha=False, grayscale=()):
    def chunk(name, data):
        return struct.pack('!I', len(data)) + name + data + struct.pack('!I', zlib.crc32(name + data))

    if grayscale:
        pixels = [bytes((shade, shade, shade, 255) if alpha else (shade, shade, shade)) for shade in grayscale]
        line = b'\0' + b''.join(pixels[x // 4 % len(pixels)] for x in range(width))
        image = line * height
    else:
        image = b''.join(b'\0' + bytes((x * 19 + y * 43 + seed * 17 + channel * 73) % 256
                                      for x in range(width) for channel in range(4 if alpha else 3)) for y in range(height))
    header = struct.pack('!IIBBBBB', width, height, 8, 6 if alpha else 2, 0, 0, 0)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header) + chunk(b'IDAT', zlib.compress(image)) + chunk(b'IEND', b'')


def bmp_image(width, height):
    line = (width * 3 + 3) & ~3
    pixels = b''.join(bytes((x * 23 + y * 31 + channel * 53) % 256
                            for x in range(width) for channel in range(3)).ljust(line, b'\0') for y in range(height))
    header = b'BM' + struct.pack('<IHHI', 54 + len(pixels), 0, 0, 54)
    return header + struct.pack('<IiiHHIIiiII', 40, width, height, 1, 24, 0, len(pixels), 0, 0, 0, 0) + pixels


def gif_image(width, height, *, frames=1, transparent=False, inset=False, delay=4):
    """Make a small four-color GIF with a finite loop and distinct frames."""
    header = b'GIF89a' + struct.pack('<HHBBB', width, height, 0xf1, 0, 0)
    palette = bytes.fromhex('141722 6086ac e29057 f5f3ec')
    animation = bytearray(header + palette + b'!\xff\x0bNETSCAPE2.0\x03\x01\x01\x00\x00')
    for index in range(frames):
        left = top = 1 if inset and index else 0
        frame_width = width - left
        frame_height = height - top
        animation.extend(b'!\xf9\x04' + struct.pack('<BHB', 4 | transparent, delay + index, 0) + b'\0')
        animation.extend(b',' + struct.pack('<HHHHB', left, top, frame_width, frame_height, 0))
        # Clearing the LZW table before each pixel keeps every code three bits wide.
        pixels = [(x + 2 * y + index) % 4 for y in range(frame_height) for x in range(frame_width)]
        codes = [code for pixel in pixels for code in (4, pixel)] + [5]
        packed = bytearray()
        buffer = bits = 0
        for code in codes:
            buffer |= code << bits
            bits += 3
            if bits >= 8:
                packed.append(buffer & 0xff)
                buffer >>= 8
                bits -= 8
        if bits:
            packed.append(buffer)
        animation.append(2)
        for offset in range(0, len(packed), 255):
            block = packed[offset:offset + 255]
            animation.append(len(block))
            animation.extend(block)
        animation.append(0)
    return bytes(animation) + b';'


def jpeg_without_metadata(data):
    """Keep the image scan and color information, omitting EXIF and editor metadata."""
    if not data.startswith(b'\xff\xd8'):
        return data
    keep = [data[:2]]
    cursor = 2
    while cursor + 4 <= len(data) and data[cursor] == 0xff:
        marker = data[cursor + 1]
        if marker in (0xda, 0xd9):
            return b''.join([*keep, data[cursor:]])
        length = int.from_bytes(data[cursor + 2:cursor + 4], 'big')
        end = cursor + 2 + length
        if length < 2 or end > len(data):
            break
        if marker not in (0xe1, 0xed, 0xfe):
            keep.append(data[cursor:end])
        cursor = end
    return data


def elf_sample(bits=64, big_endian=False, *, with_segments=False, abi=0, machine=None, rich=False,
               file_type=None, abi_version=0, flags=0, catalogue=False):
    order = '>' if big_endian else '<'
    word = 'Q' if bits == 64 else 'I'
    ident = b'\x7fELF' + bytes((2 if bits == 64 else 1, 2 if big_endian else 1, 1, abi, abi_version)) + bytes(7)
    names = b'\0.data\0.note.sample\0.shstrtab\0.metadata\0'
    header_size = 64 if bits == 64 else 52
    program_size = 56 if bits == 64 else 32
    section_size = 64 if bits == 64 else 40
    note = struct.pack(order + 'III', 7, 4, 1) + b'Sample\0\0' + b'data'
    data = b'\x01\x02\x03\x04\x08&\x15\x27' if catalogue else b'\x01\x02\x03\x04\x08\x0d\x15\x22'
    interpreter = b'/lib/ld-sample.so\0' if rich else b''
    if rich:
        note = struct.pack(order + 'III', 4, 8, 3) + b'GNU\0' + b'\x42\x72\xa8\x03\xa1\x6d\x28\x15'
    segments = (1, 4) if with_segments else ()
    if rich:
        segments += (2, 3, 6, 7, 0x6474_e550, 0x6474_e551, 0x6474_e552)
    section_types = ()
    if catalogue:
        segments += (0, 5, 8, 0x6000_0000, 0x6fff_ffff, 0x7000_0000, 0x7fff_ffff)
        section_types = (2, 4, 5, 6, 8, 10, 11, 14, 15, 0x6000_0000, 0x6fff_fff6, 0x6fff_fffe,
                         0x6fff_ffff, 0x7000_0000, 0x7fff_ffff, 0x100)
    data_at = header_size + len(segments) * program_size
    note_at = data_at + len(data)
    interp_at = note_at + len(note)
    strings_at = interp_at + len(interpreter)
    start = (strings_at + len(names) + 7) & ~7
    machines = {(32, False): 3, (64, False): 62, (32, True): 20, (64, True): 21}
    kind = file_type if file_type is not None else (3 if with_segments else 1)
    architecture = machine if machine is not None else machines[bits, big_endian]
    fields = (kind, architecture, 1, 0, header_size if segments else 0, start, flags, header_size,
              program_size if segments else 0, len(segments), section_size, 4 + len(section_types), 3)
    header = ident + struct.pack(order + 'HHI' + word * 3 + 'IHHHHHH', *fields)
    programs = b''
    locations = {3: (interp_at, len(interpreter)), 4: (note_at, len(note)),
                 0: (0, 0), 6: (header_size, len(segments) * program_size), 0x6474_e551: (0, 0)}
    for index, segment in enumerate(segments):
        offset, size = locations.get(segment, (data_at, len(data)))
        addr = 0x10000 + offset
        access = index % 7 + 1
        if bits == 64:
            programs += struct.pack(order + 'IIQQQQQQ', segment, access, offset, addr, addr, size, size, 4)
        else:
            programs += struct.pack(order + 'IIIIIIII', segment, offset, addr, addr, size, size, access, 4)
    sections = [
        (names.index(b'.data'), 1, 3, 0x10000 + data_at if with_segments else 0, data_at, len(data), 0, 0, 4, 0),
        (names.index(b'.note.sample'), 7, 0, 0, note_at, len(note), 0, 0, 4, 0),
        (names.index(b'.shstrtab'), 3, 0, 0, strings_at, len(names), 0, 0, 1, 0),
    ]
    sections.extend((names.index(b'.metadata'), kind, 6, 0, data_at, len(data), 3, 0, 4, 0)
                    for kind in section_types)
    table = bytes(section_size) + b''.join(
        struct.pack(order + 'II' + word * 4 + 'II' + word * 2, *row) for row in sections)
    return (header + programs + data + note + interpreter + names).ljust(start, b'\0') + table


def fixture_case(label, family, argv, name, value, *, stdin=False):
    body = encoded(value)
    return {'name': label, 'category': family, 'argv': argv,
            'stdin': body if stdin else '', 'files': {} if stdin else {name: body},
            '_provenance': {'kind': 'generated', 'input_family': family}}


def binary_format_inputs(archive, docs, help_text, options, turn):
    description = '\n'.join([*docs.values(), help_text])
    if re.search(r'\bELF\s+(?:file|binar|visualiz|header)', description, re.I):
        values = [(64, False), (32, False), (32, True), (64, True)]
        bits, big = values[turn % len(values)]
        name = ('sample.o', 'nested/metrics.elf', 'label space.o')[turn % 3]
        rows = [
            fixture_case(f'Inspect a {bits}-bit ELF object', 'ELF object report', [name], name,
                         elf_sample(bits, big)),
            fixture_case(f'Inspect a {bits}-bit ELF image with named program headers',
                         'ELF load segment report', ['loadable.elf'], 'loadable.elf',
                         elf_sample(bits, big, with_segments=True, rich=True, abi=(0, 3, 9)[turn % 3])),
            fixture_case('Inspect notes and size with punctuation in the filename', 'ELF report filename',
                         ["Café & map's.o"], "Café & map's.o", elf_sample(bits, big, abi=3) + bytes(1024)),
            fixture_case('Inspect a file of a different format', 'ELF format errors', ['ordinary.bin'],
                         'ordinary.bin', b'plain data; not an object file\n'),
            fixture_case('Report a truncated ELF header', 'ELF header errors', ['short.o'],
                         'short.o', elf_sample(bits, big)[:20]),
        ]
        if turn % 2 == 0:
            example = elf_sample(bits, big, with_segments=True, rich=True, catalogue=True)
            rows.append(fixture_case('Inspect named and reserved program and section types', 'ELF section type metadata',
                                     ['types.elf'], 'types.elf', example))
        for label, index in [('bitness',4), ('byte order',5)]:
            raw = bytearray(elf_sample(bits, big))
            raw[index] = 0
            rows.append(fixture_case(f'Report an unsupported ELF {label}', 'ELF identity validation',
                                     ['header.o'], 'header.o', bytes(raw)))
        variants = [(64, 62), (32, 3), (32, 40), (64, 183), (64, 243), (32, 8), (64, 22), (32, 4),
                    (32, 2), (64, 43), (32, 14), (64, 50), (32, 42), (32, 0), (64, 21),
                    (32, 1), (32, 5), (32, 6), (32, 7), (32, 9), (32, 10), (32, 19), (64, 190), (64, 224)]
        for index in range(5):
            slot = (turn * 5 + index) % len(variants)
            width, machine = variants[slot]
            osabi = (0, 1, 2, 3, 4, 6, 7, 8, 9, 10, 11, 12, 13, 255, 254)[slot % 15]
            object_type = (0, 1, 2, 3, 4, 0xfe00, 0xff00, 17)[slot % 8]
            sample = elf_sample(width, machine in (2, 4, 8, 14, 21, 22, 43), machine=machine,
                                abi=osabi, abi_version=1, flags=slot, file_type=object_type)
            rows.append(fixture_case('Inspect ELF machine and ABI metadata', 'ELF machine and ABI',
                                     ['platform.o'], 'platform.o', sample))
        return rows
    if not re.search(r'\b(?:jpeg|png|bmp|webp|tiff|gif)\b', description, re.I) or not re.search(
            r'\b(?:image|jpeg|png|gif)\b.*\b(?:convert|render|format|ascii|terminal)\b|'
            r'\b(?:convert|render|format|ascii|terminal)\b.*\b(?:image|jpeg|png|gif)\b', description, re.I):
        return []
    values = []
    if re.search(r'\bPNG\b', description, re.I):
        w, h = ((9, 5), (2, 13), (23, 7), (1, 1), (16, 16))[turn % 5]
        values.append(('input.png', rgb_png(w, h, turn % 12, alpha=bool(turn % 2))))
    if re.search(r'\bBMP\b', description):
        values.append(('input.bmp', bmp_image(6 + turn % 5, 3 + turn % 7)))
    with tarfile.open(archive, 'r:gz') as source:
        assets = sorted((entry for entry in source if entry.isfile() and
                         re.search(r'\.jpe?g$', entry.name, re.I) and 0 < entry.size <= MAX_BINARY_FIXTURE),
                        key=lambda entry: (entry.size, entry.name))
        if assets:
            entry = assets[turn % min(len(assets), 8)]
            values.append(('input.jpg', source.extractfile(entry).read()))
    rows = []
    geometry = ['-tc', '13', '-tr', '8'] if {'-tc', '-tr'} <= options.keys() else []
    if {'--save-gif', '--only-save'} <= options.keys() and re.search(r'\bGIF\b', description, re.I):
        name = 'animated.gif'
        image = gif_image(7 + turn % 5, 6 + turn % 4, frames=1 + turn % 3, transparent=bool(turn % 2))
        flags = ['--dimensions', '8,4'] if '--dimensions' in options else geometry
        animation = fixture_case('Save the conversion of a local GIF', 'GIF conversion',
                                 [*flags, '--save-gif', '.', '--only-save', name], name, image)
        animation['environment'] = {'GOMAXPROCS': '1'}
        rows.append(animation)
    for name, image in values:
        if not name.endswith('.jpg') or not {'--size', '--html'} <= options.keys():
            continue
        normal = ['--size=13x8']
        flags = [
            ('Color HTML', ['--html', '--colors', '--fill', '--verbose']),
            ('Grayscale HTML', ['--html', '--grayscale', '--html-no-bold']),
            ('Raw HTML', ['--html-raw', '--colors', '--flipx', '--flipy']),
            ('Color border', ['--colors', '--border', '--flipx']),
            ('Grayscale terminal', ['--grayscale', '--invert', '--border']),
            ('Custom text palette', ['--chars= .:o*#@', '--output=art.txt']),
            ('HTML document layout', ['--html', '--html-title=Local image', '--html-fontsize=12']),
        ]
        for label, args in flags:
            rows.append(fixture_case('Render a local JPEG using ' + label, label, [*normal, *args, name], name, image))
        if '--clear' in options:
            rows.append(fixture_case('Clear the display before showing a rendered image', 'JPEG display clearing',
                                     [*normal, '--clear', name], name, image))
        rows.insert(0, {'name': 'Report a valid image that exceeds a small process memory budget',
                        'category': 'JPEG memory limit', 'files': {name: encoded(image)},
                        'steps': [{'argv': ['--size=4096x3072', name], 'address_space_mib': 48}],
                        '_provenance': {'kind': 'generated', 'input_family': 'image memory constraints'}})
        if '--width' in options and '--height' in options:
            for argv in (['--width=6', '--height=4'], ['--height=5'], ['--width=7'], ['--width=1']):
                rows.append(fixture_case('Size a JPEG using its aspect ratio', 'JPEG aspect ratio',
                                         [*argv, name], name, image))
        if '--output' in options:
            for output in ('', 'missing/output.txt'):
                rows.append(fixture_case('Report an unavailable image output destination', 'JPEG output errors',
                                         [*normal, '--output=' + output, name], name, image))
        rows.append(fixture_case('Continue past a missing image operand', 'JPEG multiple operands',
                                 [*normal, 'missing.jpg', name], name, image))
        compact = jpeg_without_metadata(image)
        if len(compact) <= 8192:
            rows.append(fixture_case('Render JPEG image data received on standard input', 'JPEG standard input',
                                     [*normal, '-'], name, compact, stdin=True))
            rows.append(fixture_case('Render a narrow JPEG from standard input', 'JPEG stream aspect ratio',
                                     ['--width=1', '-'], name, compact, stdin=True))
        if '--chars' in options:
            rows.append(fixture_case('Report a palette with too few characters', 'JPEG palette boundary',
                                     [*normal, '--chars=.', name], name, image))
        if '--term-fit' in options:
            for argv in ([name, '--term-fit'], ['--term-fit', name]):
                row = fixture_case('Fit a local JPEG to a terminal', 'Image terminal geometry', argv, name, image)
                row['terminal_graphics'] = 'iterm2'
                rows.append(row)
            for setup, description in [({'term': 'unset'}, 'unset terminal type'),
                                       ({'term': 'unknown'}, 'unrecognized terminal type'),
                                       ({'rows': 40, 'cols': 24}, 'tall terminal geometry')]:
                row = fixture_case('Handle ' + description, 'JPEG terminal configuration',
                                   ['--term-fit', name], name, image)
                row['terminal_graphics'] = {'protocol': 'iterm2', **setup}
                rows.insert(1, row)
        if re.search(r'\b(?:URL|HTTP)\b', description, re.I):
            for path in ('fixture', 'absent'):
                rows.append({'name': 'Read a JPEG over isolated loopback', 'category': 'JPEG URL handling',
                             'argv': [*normal, f'http://127.0.0.1:18088/{path}'],
                             'files': {name: encoded(image)}, 'loopback_http': {'fixture':name},
                             '_provenance': {'kind': 'generated', 'input_family': 'local image response'}})
            rows.append({'name': 'Report a local image service that is not running', 'category': 'JPEG URL errors',
                         'argv': [*normal, 'http://127.0.0.1:18089/absent']})
        break
    rows.append({'name': 'Report a missing image file', 'category': 'Image open error', 'argv': [*geometry, 'missing.png']})
    rows.append(fixture_case('Report a text file passed as an image', 'Image format error',
                             [*geometry, 'image.txt'], 'image.txt', b'a plain text fixture\n'))
    if geometry and len(options.get('-d', [])) > 1 and re.search(r'\bPNG\b', description, re.I):
        shades = (0, 18, 40, 57, 83, 106, 128, 150, 176, 198, 219, 239, 255)
        image = rgb_png(52, 72, 0, grayscale=shades)
        for mode in ('1', '2'):
            rows.append(fixture_case('Render a grayscale ramp with dithering mode ' + mode, 'Image brightness boundaries',
                                     [*geometry, '-d', mode, 'shades.png'], 'shades.png', image))
        row = fixture_case('Render a color image to a terminal', 'Image terminal drawing',
                           ['input.png'], 'input.png', rgb_png(10, 7, turn % 5))
        row['terminal_graphics'] = 'iterm2'
        rows.append(row)
    for name, data in values[:3]:
        rows.append(fixture_case('Render a valid local image', 'Image rendering', [*geometry, name], name, data))
        if re.search(r'\b(?:stdin|standard input)\b', description, re.I):
            rows.append(fixture_case('Render an image from standard input', 'Image standard input',
                                     [*geometry, '-'], name, data, stdin=True))
        relevant = [(flag, operands) for flag, operands in options.items()
                    if re.search(r'(?:size|width|height|color|invert|flip|html|gray|ratio|background|'
                                 r'scale|brightness|chars|dither|nobg|^-[smd]$)',
                                 flag, re.I)]
        if relevant:
            offset = turn * 4 % len(relevant)
            for flag, operands in (relevant[offset:] + relevant[:offset])[:4]:
                valid_operands = [operand for operand in operands if operand not in (('invalid',), ('0',), ('-1',))]
                if valid_operands:
                    option = valid_operands[(turn + 1) % len(valid_operands)]
                    rows.append(fixture_case(f'Render an image with {flag}'[:100], f'Image rendering {flag}'[:60],
                                             [*geometry, flag, *option, name], name, data))
        if geometry and len(options.get('-d', [])) > 1:
            for mode in ('1', '2'):
                rows.append(fixture_case('Render a local image with dithering mode ' + mode, 'Image dithering ' + mode,
                                         [*geometry, '-d', mode, name], name, data))
                if options.get('-nobg') == [()]:
                    rows.append(fixture_case('Remove background while dithering', 'Image transparent background',
                                             [*geometry, '-d', mode, '-nobg', name], name, data))
        if options.get('-go') == [()]:
            rows.append(fixture_case('Emit source text for an image', 'Image source-text output',
                                     [*geometry, '-go', name], name, data))
    if geometry and re.search(r'\bHTTP(?:S)?\b', description, re.I):
        for label, path in [('Decode an image served on loopback', 'image.png'),
                            ('Unsupported HTTP image data', 'sample'), ('Report an absent local image route', 'absent')]:
            rows.append({'name': label, 'category': 'Image URL parsing',
                         'argv': [*geometry, f'http://127.0.0.1:18088/{path}'], 'loopback_http': True,
                         '_provenance': {'kind':'generated','input_family':'local image response'}})
        rows.append({'name': 'Report an unavailable local image service', 'category': 'Image URL connection error',
                     'argv': [*geometry, 'http://127.0.0.1:18089/image.png']})
    if geometry and '-m' in options and re.search(r'\bmatte\b', description, re.I):
        rows.append(fixture_case('Report an invalid matte color', 'Image matte validation',
                                 [*geometry, '-m', 'wrong-color', 'image.png'], 'image.png', rgb_png(3, 3, 0)))
    return rows
