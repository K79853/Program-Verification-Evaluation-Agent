"""Build terminal interactions from project capabilities and repeatable anchors."""
from itertools import combinations, zip_longest
from pathlib import PurePosixPath
import re
import tarfile

from .sandbox import probe_many
from .suites import clean_case


TERMINAL_LIBRARY = re.compile(r'\b(?:n?curses\w*|ratatui|crossterm|termion|tcell|bubbletea|termbox|ftxui)\b', re.I)
TERMINAL_OPTION = re.compile(r'(?m)^\s*((?:-[A-Za-z],\s*)?--[\w-]+|-[A-Za-z])\s+<([0-9]+)[-–]([0-9]+)>')
OPTION_DOC = re.compile(r'(?m)^[ \t]*((?:-[A-Za-z],\s*)?--[\w-]+|-[A-Za-z])\s+(<[^>]+>|[\w-]+)\s{2,}([^\n]+)')
GEOMETRIES = ((24, 80), (18, 52), (38, 112), (10, 36), (28, 72), (14, 108))
CLOCKS = (1704164645, 1704153600, 1704196800, 1704240001, 1704200640, 1704247199)


def key_examples(docs, source_text):
    actions = []
    toggles = []
    exit_key = '\x03'
    section = re.search(r'(?ims)^\.(?:SH|SS)[ \t]+"?(?:COMMANDS|KEYSTROKES|KEY BINDINGS)"?[^\n]*\n'
                        r'(.*?)(?=^\.(?:SH|SS)\b|\Z)', docs)
    if section:
        for item in re.split(r'(?m)^\.TP[^\n]*\n', section[1]):
            head, _, description = item.partition('\n')
            head = re.sub(r'\\f[BRIP]|\\(?=-)|^\.[BIR]\s+', '', head).strip().strip('"')
            if re.fullmatch(r'[A-Za-z](?:\s*,\s*[A-Za-z])*', head):
                keys = [value.strip() for value in head.split(',')]
                if re.search(r'\bquit\b', description, re.I):
                    exit_key = keys[0]
                else:
                    actions.extend(keys)
                    if re.search(r'\b(?:toggle|switch)(?:s|es)?\b', description, re.I):
                        toggles.extend(keys)
            elif match := re.fullmatch(r'\[?([0-9])-([0-9])\]?', head):
                actions.extend((match[1], match[2]))
            elif re.fullmatch(r'[!@#$%^&*()?]+(?:\s+[!@#$%^&*()?]+)*', head):
                actions.extend(head.split())
    known = {'Backspace': '\x7f', 'Enter': '\r', 'Left': '\x1b[D', 'Right': '\x1b[C',
             'Up': '\x1b[A', 'Down': '\x1b[B', 'Tab': '\t', 'Esc': '\x1b'}
    keys_docs = docs.replace('<kbd>', '`').replace('</kbd>', '`')
    for keys, description in re.findall(r'(?m)^\|?[ \t]*([^|\r\n]+)\|[ \t]*([^|\r\n]+)', keys_docs):
        safe = re.search(r'\b(?:move|scroll|toggle|switch|expand|collapse|help|navigate|quit|exit|reset|jump|zoom|find)\b',
                         description, re.I)
        if not safe:
            continue
        entries = re.findall(r'`([A-Za-z?#]|Backspace|Enter|Tab|Esc|Ctrl\s*\+\s*[a-z])`', keys, re.I)
        for value in entries:
            if value.lower().startswith('ctrl'):
                key = chr(ord(value[-1].lower()) - 96)
            else:
                key = known.get(value, value)
            if re.search(r'\b(?:quit|exit)\b', description, re.I):
                exit_key = key
                break
            actions.append(key)
    actions.extend(known[name] for name in re.findall(r'\bKeyCode::(\w+)\b', source_text) if name in known)
    actions.extend(known[name] for name in re.findall(r'\bEvent::Arrow(\w+)\b', source_text) if name in known)
    actions.extend(re.findall(r'''\bEvent::Character\(["']([A-Za-z+-])["']\)''', source_text))
    if exit_key == '\x03':
        exit_match = re.search(r'''Event::Character\(["']([A-Za-z])["']\)[^{}]{0,70}\{[^{}]{0,70}ExitLoopClosure''',
                               source_text)
        if exit_match:
            exit_key = exit_match[1]
    if re.search(r'\bnavigation\b', docs, re.I):
        actions.extend(re.findall(r'\x60([hjkl])\x60', docs))
    if re.search(r'\b(?:type|typing)\b', docs, re.I):
        actions.extend(('a', ' ', 'aa', 'a\x7f', '\x08'))
    return list(dict.fromkeys(key for key in actions if key != exit_key)), exit_key, list(dict.fromkeys(toggles))


def documented_movement(docs):
    for paragraph in re.split(r'(?m)^\.TP[^\n]*\n', docs):
        first, _, body = paragraph.partition('\n')
        if re.fullmatch(r'[A-Za-z](?:\s*,\s*[A-Za-z]){3}', first.strip()) and 'movement' in body[:250].lower():
            # Exercise movement in both directions from the same initial position.
            return [key.strip().lower() for key in first.split(',')]
    return []


def seed(name, label, argv, terminal, files=None):
    return {'name': name, 'category': label, 'argv': argv, 'stdin': '', 'files': files or {}, 'terminal': terminal}


def terminal_options(help_text):
    descriptions = [(flags.split(',')[-1].strip(), operand, detail)
                    for flags, operand, detail in OPTION_DOC.findall(help_text)]
    redraw = [(flag, '35000000' if 'nanosecond' in detail else '0') for flag, _, detail in descriptions
              if 'delay' in detail.lower() and 'redraw' in detail.lower()]
    pacing = [entry for flag, value in dict(redraw).items() for entry in (flag, value)]
    layouts = list(dict.fromkeys(flag for flag, operand, _ in descriptions if operand == '<layout>'))
    wordlist = next((flag for flag, _, detail in descriptions
                    if re.search(r'\bcomma[- ]separated\s+(?:wordlist|word list)\s+file\b', detail, re.I)), None)
    repeat = next((flag for flag, _, detail in descriptions if re.search(r'\bhow often to repeat\b', detail, re.I)), None)
    group = next((flag for flag, _, detail in descriptions
                  if re.search(r'\bhow many different .* in a single\b', detail, re.I)), None)
    device = next((flag for flag, operand, _ in descriptions if operand in ('tty', '<tty>')), None)
    date_format = next((flag for flag, _, detail in descriptions if 'date format' in detail.lower()), None)
    switches = re.findall(r'(?m)^[ \t]*(-[A-Za-z]|--[\w-]+)[ \t]{2,}(\S[^\n]*)', help_text)
    keep_running = next((flag for flag, detail in switches if re.search(r'\bdo not quit\b', detail, re.I)), None)
    screensaver = next((flag for flag, detail in switches if re.search(r'\bscreen ?saver\b', detail, re.I)), None)
    return {'pacing': pacing, 'layouts': layouts, 'wordlist': wordlist, 'repeat': repeat, 'group': group,
            'device': device, 'date_format': date_format,
            'keep_running': keep_running, 'screensaver': screensaver}


def man_terminal_options(text):
    flags = {}
    for paragraph in re.split(r'(?m)^\.T[PP][^\n]*\n', text):
        head, _, description = paragraph.partition('\n')
        if match := re.fullmatch(r'\.[BI]\s+"?(-[A-Za-z]|--[\w-]+)(?:\s+([\w-]+))?"?', head.replace(r'\-', '-')):
            flags[match[1]] = (match[2], description.split('\n.', 1)[0].lower())
    return flags


def local_terminal_anchors(description):
    text = description.lower()
    local = {'sample/a.txt': 'line one\nLabel: Tea\n', 'sample/b.log': 'line two\nLabel: Coffee\n',
             'sample/sub/item.txt': 'nested record\n', 'sample/.note': 'hidden sample\n'}
    profiles = []
    if 'folded stack' in text:
        stack = 'root;parse;read 8\nroot;parse;tokenize 5\nroot;write;flush 3\nroot;write 2\n'
        profiles.append((['fixture.folded'], {'fixture.folded': stack}, {}))
    if 'git commit graph' in text:
        profiles.append(([], {}, {'git_history': ['chore: initial layout', 'feat: add sample rows',
                                                 'docs: explain records', 'fix: preserve empty labels']}))
    if re.search(r'\bfile (?:manager|explorer|navigator)\b', text):
        profiles.append((['sample'], local, {}))
        profiles.append(([], local, {}))
    if 'search and replace' in text and '--project-root' in text:
        profiles.append((['--project-root', 'sample'], local, {}))
    if 'obj file' in text:
        mesh = 'o sample\nv 0 0 0\nv 1 0 0\nv 0 1 0\nv 0 0 1\nf 1 2 3\nf 1 3 4\nf 1 4 2\nf 2 4 3\n'
        profiles.append((['fixture.obj'], {'fixture.obj': mesh}, {}))
    if re.search(r'\binteractive grep\b|\binteractive search\b[^\n]*\bgrep\b', text):
        profiles.append((['Label', 'sample'], local, {}))
    return profiles


def terminal_discovery(archive, docs, help_text, image, exe):
    description = '\n'.join(docs.values())
    with tarfile.open(archive, 'r:gz') as source:
        files = source.getnames()
        declarations = '\n'.join(source.extractfile(name).read(60000).decode(errors='replace') for name in files
                                 if PurePosixPath(name).name in ('Cargo.toml', 'Makefile', 'go.mod', 'CMakeLists.txt'))
        if not TERMINAL_LIBRARY.search(declarations + description):
            return None
        sources = '\n'.join(source.extractfile(name).read(64000).decode(errors='replace') for name in files
                            if name.endswith(('.rs', '.go', '.c', '.cc', '.cpp', '.cxx'))
                            and (name.startswith(('src/', 'cmd/')) or '/src/' in name or '/' not in name))[:220000]
    actions, quit_key, toggles = key_examples(description, sources)
    clock = bool(re.search(r'\b(?:digital clock|strftime|wall clock)\b', description, re.I))
    terminal = {'rows': 24, 'cols': 88, 'quit': quit_key, 'settle_ms': 230}
    typed = terminal_options(help_text)
    man = man_terminal_options(description)
    controlled_random = bool(re.search(r'\bsrand\(\s*(?:\([^)]*\)\s*)?time\(', sources))
    if controlled_random:
        terminal['epoch'] = CLOCKS[0]
    if clock:
        terminal['epoch'] = CLOCKS[0]
        terminal['exit_signal'] = 'TERM'
    else:
        delay = next((flag for flag, (operand, detail) in man.items()
                      if operand and re.search(r'\b(?:screen update|redraw) delay\b', detail)), None)
        if delay:
            typed['pacing'] = [delay, '1']
        typed['screensaver'] = typed['screensaver'] or next((flag for flag, (_, detail) in man.items()
                                                             if 'screensaver' in detail), None)
        typed['keep_running'] = typed['keep_running'] or next((flag for flag, (_, detail) in man.items()
                                                               if 'unable to quit' in detail), None)
        typed['device'] = typed['device'] or next((flag for flag, (operand, _) in man.items()
                                                   if operand == 'tty'), None)
        typed['message'] = next((flag for flag, (operand, _) in man.items() if operand == 'message'), None)
        typed['colour'] = next((flag for flag, (operand, _) in man.items() if operand in ('color', 'colour')), None)
    minima = [(flag.split(',')[-1].strip(), lower) for flag, lower, upper in TERMINAL_OPTION.findall(help_text)
              if int(upper) > int(lower)]
    minima = list(dict(minima).items())[:4]
    operands = [[], *[[a, va, b, vb] for (a, va), (b, vb) in combinations(minima, 2)]]
    if typed['pacing']:
        operands.append(typed['pacing'])
    anchors = [(argv, {}, {}) for argv in operands]
    if re.search(r'\bJSON\b', description, re.I):
        body = '{"site":"example","records":[{"label":"Café","count":7},{"label":"Tea","count":2}],' \
               '"nested":{"enabled":true,"values":[1,2,3]}}\n'
        anchors.append((['fixture.json'], {'fixture.json': body}, {}))
    animated = re.search(r'\b(?:scrolling|animated|random)\b[^\n]{0,60}\b(?:screen|characters|animation)\b',
                         description, re.I)
    projections = ('activity',) if animated else ('exact', 'shape', 'activity')
    for argv, fixtures, extras in local_terminal_anchors(description + '\n' + help_text):
        anchors.insert(0, (argv, fixtures, {**extras, 'normalize_cwd': True}))
    cases = []
    for argv, fixtures, extras in anchors:
        observation = {**terminal}
        if extras.get('normalize_cwd'):
            observation['workspace_paths'] = True
        for projection in projections:
            case = seed('Terminal anchor', 'terminal initial', argv,
                        {**observation, 'projection': projection}, fixtures)
            if 'git_history' in extras:
                case['git_history'] = extras['git_history']
            cases.append(clean_case(case, binary_fixtures=True))
    first = probe_many(image, exe, cases)
    runnable = [(case, row['observed']) for case, row in zip(cases, first, strict=True) if 'error' not in row['observed']]
    second = probe_many(image, exe, [case for case, _ in runnable])
    stable = [case for (case, expected), row in zip(runnable, second, strict=True) if expected == row['observed']]
    if not stable:
        return None
    order = {'exact': 0, 'shape': 1, 'activity': 2}
    stable.sort(key=lambda case: (order[case['terminal']['projection']],
                                  not (case['files'] or case.get('git_history')), -len(case['argv'])))
    distinct = {}
    for case in stable:
        distinct.setdefault(tuple(case['argv']), case)
    json_viewer = bool(re.search(r'\bJSON\b', description, re.I) and 'ftxui' in declarations.lower())
    return {'anchors': list(distinct.values())[:3], 'keys': actions, 'clocked': clock, 'json_viewer': json_viewer,
            'movement': documented_movement(description), 'toggles': toggles,
            'controlled_random': controlled_random, **typed}


def terminal_candidates(profile, options, turn):
    if profile is None:
        return []
    anchors = profile['anchors']
    source = anchors[turn % len(anchors)]
    base = source['argv']
    terminal = source['terminal']
    base_files = source['files']
    rows, cols = GEOMETRIES[turn % len(GEOMETRIES)]
    view = {**terminal, 'rows': rows, 'cols': cols}
    if profile['clocked'] or profile['controlled_random']:
        view['epoch'] = CLOCKS[(turn // len(GEOMETRIES) + turn) % len(CLOCKS)]
    geometry = [seed('Terminal geometry', 'terminal geometry', base, view),
                seed('Terminal resize', 'terminal geometry', base, {**view, 'actions': [{'rows': 30, 'cols': 100}]})]
    keys = profile['keys']
    interaction = {**view, 'rows': terminal['rows'], 'cols': terminal['cols']}
    lifecycle = []
    if profile['clocked'] and profile['date_format']:
        advancing = {key: value for key, value in interaction.items() if key != 'epoch'}
        lifecycle.append(seed('Displayed time updates between frames', 'terminal clock updates',
                              [*base, profile['date_format'], '%H:%M:%S'],
                              {**advancing, 'projection': 'changes', 'actions': [{'wait_ms': 1200}]}))
    if profile['movement']:
        chosen = profile['movement'][turn % len(profile['movement']):] + profile['movement'][:turn % len(profile['movement'])]
        lifecycle.append(seed('Terminal movement and return', 'terminal movement', base, {**interaction, 'actions': chosen}))
    if device := profile['device']:
        lifecycle.append(seed('Use the private terminal device', 'terminal device argument',
                              [*base, device, '/dev/tty'], interaction))
        lifecycle.append({'name': 'Terminal device without a controlling terminal', 'category': 'terminal device error',
                          'argv': [device, '/dev/tty'], 'stdin': ''})
    if toggles := profile['toggles']:
        key = toggles[turn % len(toggles)]
        lifecycle.append(seed('Toggle a terminal setting twice', 'terminal reversible setting', base,
                              {**interaction, 'actions': [key, key]}))
    if profile['keep_running']:
        flags = [profile['keep_running']]
        if profile['screensaver'] and turn % 2 == 0:
            flags.insert(0, profile['screensaver'])
        keys_to_try = [interaction['quit'], next((key for key in keys if key.isdecimal()), ' ')]
        lifecycle.append(seed('Terminal ignores quit key until signalled', 'terminal exit control',
                              [*base, *flags], {**interaction, 'exit_signal': interaction.get('exit_signal', 'INT'),
                                                'actions': keys_to_try}))
    if profile['screensaver']:
        lifecycle.append(seed('Terminal exits on a regular key', 'terminal exit control',
                              [*base, profile['screensaver']], {**interaction, 'actions': ['x']}))
    if message := profile.get('message'):
        text = ('Local display', 'Shift update', 'Ready')[turn % 3]
        lifecycle.append(seed('Displays the configured text', 'terminal configured text', [*base, message, text],
                              {**interaction, 'projection': 'text', 'text': text}))
        if keep_running := profile['keep_running']:
            lifecycle.append(seed('Keeps the configured text while waiting for a signal', 'terminal exit with text',
                                  [*base, keep_running, message, text],
                                  {**interaction, 'projection': 'text', 'text': text, 'exit_signal': 'INT'}))
    if interaction['projection'] == 'activity':
        for term in ('linux', 'vt100'):
            lifecycle.append(seed('Terminal compatibility ' + term, 'terminal compatibility', base,
                                  {**interaction, 'term': term}))
        signals = ('INT', 'TERM', 'QUIT')
        lifecycle.append(seed('Handle a signal while rendering', 'terminal signal handling', base,
                              {**interaction, 'actions': [{'signal': signals[turn % len(signals)]}]}))
        palette_keys = [key for key in keys if key in '!@#$%^&*()']
        if palette_keys:
            start = turn * 3 % len(palette_keys)
            selected = (palette_keys[start:] + palette_keys[:start])[:min(4, len(palette_keys))]
            lifecycle.append(seed('Apply sequential color keys', 'terminal palette transitions', base,
                                  {**interaction, 'actions': selected}))
        if colour := profile.get('colour'):
            choices = [row[0] for row in options.get(colour, []) if len(row) == 1 and row[0] != 'invalid']
            if choices:
                index = turn % len(choices)
                for paint in (choices[index], choices[-index - 1]):
                    lifecycle.append(seed('Start with color ' + paint, 'terminal startup color',
                                          [*base, colour, paint], interaction))
        if keep_running := profile['keep_running']:
            lifecycle.append(seed('Exits an active terminal on a quit signal', 'terminal signal handling',
                                  [*base, keep_running], {**interaction, 'exit_signal': 'QUIT'}))
        switches = [flag for flag, operands in options.items() if operands == [()]
                    and flag not in base and flag not in
                    (profile['keep_running'], profile['screensaver'], '-h', '-V', '--help', '--version')]
        if len(switches) > 1:
            offset = turn * 3 % len(switches)
            for index in range(min(3, len(switches))):
                left, right = switches[(offset + index) % len(switches)], switches[(offset + index + 1) % len(switches)]
                lifecycle.append(seed('Combine documented terminal settings', 'terminal paired settings',
                                      [*base, left, right], {**interaction, 'actions': keys[:2]}))
    key_cases = []
    for index in range(min(len(keys), 5)):
        key = keys[(turn * 5 + index) % len(keys)]
        label = 'terminal key ' + key.encode().hex()
        key_cases.append(seed(label, label, base, {**interaction, 'actions': [key]}))
        if turn and len(keys) > 1:
            other = keys[(turn + index + 1) % len(keys)]
            key_cases.append(seed('Terminal key sequence', 'terminal key sequences', base, {**interaction, 'actions': [key, other]}))
    ordered = [(opt, entries) for opt, entries in options.items() if opt not in base]
    option_cases = []
    for index in range(min(len(ordered), 9)):
        flag, values = ordered[(turn * 9 + index) % len(ordered)]
        value = values[turn % len(values)]
        label = 'terminal option ' + flag
        option_cases.append(seed(label, label, [*base, flag, *value], interaction))
    layouts = []
    if len(profile['layouts']) == 2:
        first, second = profile['layouts']
        left, right = options.get(first, []), options.get(second, [])
        if len(left) > 1 and len(right) > 1:
            for index in range(min(3, len(left))):
                start = (turn * 3 + index) % len(left)
                end = (turn + start + 1) % len(right)
                label = 'Terminal layout pair'
                case = seed(label, label, [*base, first, *left[start], second, *right[end]],
                            {**interaction, 'actions': ['a', '\x7f']})
                layouts.append(case)
    sources = []
    if wordlist := profile['wordlist']:
        if not profile['clocked'] and profile['repeat'] and profile['group']:
            counts = {profile['repeat'], profile['group']}
            args = [arg for flag, value in zip(base[::2], base[1::2]) if flag not in counts for arg in (flag, value)]
            args.extend((wordlist, 'sample.csv', profile['repeat'], '1', profile['group'], '1'))
            input_files = {'sample.csv': 'map\n'}
            for label, buttons in [('complete', ['map ']), ('correct and complete', ['max', '\x7f', 'p ']),
                                   ('clear a word', ['m m', '\x08'])]:
                sources.append(seed('Terminal typing: ' + label, 'terminal typing',
                                    args, {**interaction, 'projection': 'rates', 'actions': buttons}, input_files))
        for filename, body in [('words.csv', 'mend,play\nfold,rest\n'), ('single.csv', 'map\n')]:
            case = seed('Terminal word list', 'terminal file input', [*base, wordlist, filename],
                        {**interaction, 'actions': ['a', '\x7f']}, {filename: body})
            sources.append(case)
        for value in options.get(wordlist, [])[:12]:
            if len(value) == 1 and re.fullmatch(r'[\w-]+', value[0]) and value[0] not in ('invalid', 'missing-file'):
                sources.append(seed('Terminal built-in input set', 'terminal input selection',
                                    [*base, wordlist, *value], interaction))
        offset = turn % len(sources)
        sources = sources[offset:] + sources[:offset]
    if base_files:
        for case in [*geometry, *lifecycle, *key_cases, *option_cases, *layouts]:
            case['files'] = base_files
    if history := source.get('git_history'):
        for case in [*geometry, *lifecycle, *key_cases, *option_cases, *layouts]:
            if 'terminal' in case:
                case['git_history'] = history
    if profile.get('json_viewer'):
        variants = (
            ('[{"name":"Café","qty":2},{"size":7,"name":null},{"qty":false,"tag":"local"}]\n', ['+', '\x1b[C', '\r']),
            ('{"outer":{"owner":{"name":"fixture","values":[true,2,null]}},"flag":false}\n', ['+', '\x1b[B', '-']),
            ('["first",null,false,4.75,{"a":[],"b":{}},["local","nested"]]\n', ['G', 'gg', '\x1b[6~']),
        )
        text, actions = variants[turn % len(variants)]
        fixture = {'viewer.json': text}
        cfg = {**interaction, 'actions': actions}
        sources.extend([
            seed('Navigate a structured JSON document', 'Terminal JSON navigation', ['viewer.json'], cfg, fixture),
            seed('Navigate JSON delivered on redirected standard input', 'Terminal JSON standard input', [],
                 {**cfg, 'stdin_file': 'viewer.json'}, fixture),
        ])
        scalar = ('true', 'null', '17.5', '"status"')[turn % 4]
        sources.append(seed('Render a scalar JSON document', 'Terminal JSON scalar', ['viewer.json'], interaction,
                            {'viewer.json': scalar}))
        sources.append(seed('Scroll the structured document using terminal mouse reports', 'Terminal JSON scrolling',
                            ['viewer.json'], {**interaction, 'actions': ['\x1b[<65;4;5M', '\x1b[<64;4;5M']}, fixture))
        table = {'table.json': '[{"word":"Map","count":7},{"word":"Book","count":2}]\n'}
        sources.insert(0, seed('Switch a row array to a table and return to the array',
                               'Terminal JSON display modes', ['table.json'],
                               {**interaction, 'actions': ['\x1b[C', '\r', '\r']}, table))
        sources.insert(1, seed('Toggle the root of a JSON tree from the keyboard',
                               'Terminal JSON toggle', ['viewer.json'],
                               {**interaction, 'actions': [' ', '\r']}, fixture))
        if options.get('--fullscreen') == [()]:
            sources.append(seed('Navigate in the documented fullscreen mode', 'Terminal JSON fullscreen',
                                ['--fullscreen', 'viewer.json'], cfg, fixture))
    return [case for group in zip_longest(geometry, lifecycle, key_cases, option_cases, layouts, sources)
            for case in group if case is not None]
