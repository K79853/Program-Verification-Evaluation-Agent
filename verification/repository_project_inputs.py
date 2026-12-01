"""Exercise command-line programs with small throwaway projects and file trees."""
import base64
import hashlib
import re


def project_case(name, family, argv, *, files=None, stdin='', **extra):
    return {'name': name, 'category': family, 'argv': argv, 'stdin': stdin, 'files': files or {}, **extra,
            '_provenance': {'kind': 'generated', 'input_family': family}}


def git_inputs(options, turn):
    history = [
        'chore: start sample project',
        'feat(parser): add records',
        'fix: preserve empty fields',
        'docs: explain file layout',
        'feat(ui): show result totals',
    ]
    if turn % 3 == 1:
        history[2] = 'fix(parser): preserve spaces (fixes #12)'
    elif turn % 3 == 2:
        history[1] = 'feat!: change label format'
    config = {'CHANGELOG.md': '# Changelog\n\n## 0.1.0\n\n- Initial release\n'}
    local_config = '--from-latest-tag' in options and '--config' in options and '--changelog' in options
    if local_config:
        config['.clog.toml'] = '[clog]\n'
    modes = {
        '--from-latest-tag': [()],
        '--out-file': [('release.md',)], '--outfile': [('release.md',)],
        '--infile': [('CHANGELOG.md',)], '--changelog': [('CHANGELOG.md',)], '--major': [()],
        '--minor': [()], '--patch': [()], '--from': [('HEAD~2',)],
        '--setversion': [('1.2.3',)], '--repository': [('https://example.invalid/sample/project',)],
        '--subtitle': [('Local release notes',)], '--to': [('HEAD~1',)],
    }
    rows = [project_case('Produce a local changelog', 'Git history changelog', [],
                         git_history=history, files=config)]
    flags = [(flag, args) for flag, args in modes.items() if flag in options]
    if flags:
        offset = turn * 4 % len(flags)
        for flag, args in (flags[offset:] + flags[:offset])[:4]:
            operands = [flag, *args[turn % len(args)]]
            rows.append(project_case('Produce a changelog with ' + flag, 'Git changelog ' + flag,
                                     operands, git_history=history, files=config))
    if '--format' in options:
        for output in ('markdown', 'json'):
            rows.append(project_case('Produce a local changelog in ' + output, 'Git changelog output format',
                                     ['--format', output], git_history=history, files=config))
    if {'--link-style', '--repository'} <= options.keys():
        for style in ('github', 'gitlab', 'stash', 'cgit'):
            args = ['--link-style', style, '--repository', 'https://example.invalid/sample/project']
            rows.append(project_case('Format repository links with ' + style, 'Git changelog link style',
                                     args, git_history=history, files=config))
    dirs = [flag for flag in ('--git-dir', '--work-tree') if flag in options]
    paths = {'--git-dir': '.git', '--work-tree': '.'}
    for directory_flags in [[flag] for flag in dirs] + ([dirs] if len(dirs) == 2 else []):
        args = [value for flag in directory_flags for value in (flag, paths[flag])]
        rows.append(project_case('Select the local Git history location', 'Git changelog repository paths',
                                 args, git_history=history, files=config))
    if local_config:
        alt = {**config, 'release.toml': '[clog]\n'}
        rows.append(project_case('Apply a project changelog configuration', 'Git changelog configuration',
                                 ['--config', 'release.toml'], git_history=history, files=alt))
        if '--patch' in options:
            rows.append(project_case('Bump a release with an unprefixed version tag', 'Git changelog tag version',
                                     ['--patch'], git_history=history, git_tag='1.4.3', files=config))
        for case in rows:
            case['stdout_normalizer'] = 'elapsed_footer'
    return rows


def shell_text_inputs(options, turn):
    scripts = (
        '#!/bin/sh\nname=sample\nprintf "%s\\n" $name\n',
        '#!/bin/sh\nfor file in "$@"; do\n  printf "%s\\n" $file\ndone\n',
        '#!/bin/sh\nif [ -n "$1" ]; then\n  item=$(printf "%s" "$1")\n  printf "%s" $item\nfi\n',
        '#!/bin/sh\ncat <<EOF\nSample text $1\nEOF\ncat <<\'LITERAL\'\nNo expansion $1\nLITERAL\n',
        '#!/bin/sh\nvalue=${1:-sample}\ncase "$value" in\n  f*) printf "%s" $value ;;\nesac\n',
        '#!/bin/bash\nvalues=(one "two words")\nfor v in "${values[@]}"; do echo $v; done\n',
        '#!/bin/sh\nfirst=$(printf "%s" "$(printf local)")\nsecond="$first"\n# keep "$second" literal\n',
        '#!/bin/bash\nwhile read -r item; do\n  if ! valid $item; then\n    printf "%s" "${item%%/*}"\n'
        '  elif [ "$item" = blue ]; then\n    continue\n  fi\ndone\n',
        '#!/bin/bash\nrun() {\n  declare -a results=(one "long value")\n  local value=$1\n'
        '  readonly count=2\n  printf "%s\\n" "${results[@]}" $value\n}\n',
        '#!/bin/bash\nfor ((i=0; i < 5; i++)); do\n  value=$((i+2))\n'
        '  [[ $value -eq 3 ]] && printf "%s" $value\ndone\n',
        '#!/bin/sh\nname=$1\nprintf "%s" "${name:+present}" "${name%-suffix}" "${#name}"\n'
        'printf "%s" $' + "'item\\tencoded'" + '\n',
        '#!/bin/bash\nselect item in "first item" second; do\n  case "$item" in\n'
        '    "") break ;;\n    *) printf "%s" $item ;;\n  esac\ndone\n',
    )
    script = scripts[turn % len(scripts)]
    rows = [project_case('Read a local shell script', 'Shell file syntax', ['script.sh'], files={'script.sh': script}),
            project_case('Read shell text through standard input', 'Shell stdin syntax', [], stdin=script),
            project_case('Read shell text through an empty filename operand', 'Shell stdin filename', [''], stdin=script)]
    relevant = [flag for flag, values in options.items() if values == [()] and re.search(
        r'(?:check|replace|syntax|color|transform|suggest|diff)', flag, re.I)]
    for flag in relevant[:6]:
        rows.append(project_case('Analyze shell syntax with ' + flag, 'Shell syntax ' + flag,
                                 [flag, 'script.sh'], files={'script.sh': script}))
    grammar = (
        "cat <<\\TEXT\na literal $name\nTEXT\n",
        "cat <<\"DO\\\"C\"\na literal $name\nDO\"C\n",
        "cat <<-\t'END'\n\t$name\n\tEND\n",
        "cat <<START\t# note\n$name\nSTART\n",
        "cat <<WORD\\\nREST\n$name\nWORDREST\n",
        "cat <<\"DO\\\nNE\"\n$name\nDONE\n",
        "values[1]=blue\nvalues[index+1]+=red\nprintf '%s\\n' ${values[1]} $*\n",
        "values[3]=green\nitem=$((4 + 5 # annotation\n))\nprintf '%s' $item\n",
        "printf '%s' $",
        "cat << UNFINISHED",
    )
    offset = turn % 2
    for number in range(offset, len(grammar), 2):
        flags = ['--transform'] if options.get('--transform') == [()] else []
        rows.append(project_case('Analyze shell grammar boundary ' + str(number + 1),
                                 'Shell grammar boundaries', [*flags, 'grammar.sh'],
                                 files={'grammar.sh': '#!/bin/bash\n' + grammar[number]}))
    if options.get('--suggest') == [()]:
        rows.append(project_case('Show a quoting diff on mixed Unicode and consecutive substitutions',
                                 'Shell quoting diff', ['--suggest', 'quote.sh'],
                                 files={'quote.sh': 'label="été"\nprintf "%s" $label${1}$(printf two)\n'}))
    return rows


def disk_inputs(options, turn):
    names = ('workspace/a.txt', 'workspace/big.log', 'workspace/deep/value.txt', 'workspace/.hidden')
    files = {name: ('sample' + str(i)) * (65 + 45 * ((turn + i) % 7)) for i, name in enumerate(names)}
    rows = [project_case('Summarize a small directory tree', 'Directory tree', ['workspace'], files=files)]
    flags = [(flag, values) for flag, values in options.items() if re.search(
        r'(?:depth|size|sort|hidden|exclude|ignore|depth|bytes|level|^-[dagsb]$)', flag, re.I)]
    if flags:
        offset = turn * 3 % len(flags)
        for flag, values in (flags[offset:] + flags[:offset])[:3]:
            args = [flag, *(('*.log',) if re.search(r'exclude|ignore', flag) else values[turn % len(values)])]
            rows.append(project_case('Summarize a tree with ' + flag, 'Directory tree ' + flag,
                                     [*args, 'workspace'], files=files))
    fixtures = {'sample/tiny.txt': 'small\n', 'sample/notes.txt': 'x' * 1023,
                'sample/sub/group.dat': 'y' * 1024, 'sample/sub/deep/large.dat': 'z' * 7100}
    if {'--depth', '--aggr'} <= options.keys():
        for flag_set in ([f'--depth={turn % 4}'], ['--aggr=' + ('1K', '2K', '8K')[turn % 3]],
                         ['--depth=2', '--aggr=1024']):
            rows.append(project_case('Exercise directory depth and quantity boundaries',
                                     'Directory size and depth', [*flag_set, 'sample'], files=fixtures))
    for combo in (['--usage', '--bytes'], ['--files-only', '--ascii'], ['--no-hidden', '--bytes']):
        if all(flag in options for flag in combo):
            rows.append(project_case('Show a bounded tree with documented display options',
                                     'Directory size presentation', [*combo, 'sample'], files=fixtures))
    if '--exclude' in options:
        rows.append(project_case('Compare a directory with and without excluded entries',
                                 'Directory excluded entries', [], files=fixtures,
                                 steps=[{'argv': ['sample']}, {'argv': ['--exclude', 'sub', 'sample']}]))
    if '--ascii' in options:
        rows.append(project_case('Compare the ASCII and colored tree presentation', 'Directory color configuration',
                                 [], files=fixtures, steps=[{'argv': ['sample']}, {'argv': ['--ascii', 'sample']}],
                                 environment={'LS_COLORS': 'di=01;34:*.txt=00;32'}))
    if '--bytes' in options:
        rows.append(project_case('Summarize separate local operands as a collection', 'Directory multiple operands',
                                 ['--bytes', 'left', 'right'],
                                 files={'left/alpha.txt': 'a' * 630, 'right/beta.txt': 'b' * 1875}))
        entries = {f'{unit}.dat': {'kind': 'sparse', 'size': size}
                   for unit, size in [('mib', 2 * 1024 ** 2), ('gib', 2 * 1024 ** 3), ('tib', 1024 ** 4)]}
        rows.append(project_case('Report apparent sizes at binary unit boundaries', 'Directory size units',
                                 list(entries), filesystem=entries))
        rows.append(project_case('Distinguish allocated blocks from apparent sizes', 'Directory sparse files',
                                 [], steps=[{'argv': ['--bytes', *entries]},
                                            {'argv': ['--bytes', '--usage', *entries]}],
                                 filesystem=entries))
    if '--aggr' in options:
        unit = ('G', 'T', '')[turn % 3]
        rows.append(project_case('Use a documented aggregate size unit', 'Directory aggregation units',
                                 ['--aggr=2' + unit, 'sample'], files=fixtures))
    if '--ascii' in options:
        entries = {'entries/alias.txt': {'kind': 'symlink', 'target': 'actual.txt'},
                   'entries/missing.txt': {'kind': 'symlink', 'target': 'unavailable.txt'},
                   'entries/shared': {'kind': 'directory', 'world_writable': True},
                   'entries/unreadable': {'kind': 'directory', 'readable': False}}
        color_config = 'ln=01;36:or=01;31:ow=01;33:di=01;34:fi=00;33:ex=01;32'
        metadata = {'actual.txt': 'outside the tree operand\n', 'entries/actual.txt': 'sample record\n'}
        rows[0:0] = [
            project_case('Display links and writable directories inside a local tree', 'Directory metadata',
                         ['entries'], files=metadata, filesystem=entries, environment={'LS_COLORS': color_config}),
            project_case('Use fallback colors for an unresolved link and ordinary files', 'Directory color fallback',
                         ['entries'], files=metadata, filesystem=entries, environment={'LS_COLORS': 'fi=00;32:bd=01;31'}),
            project_case('Show entries at deep indentation in a narrow directory listing', 'Directory deep layout',
                         ['entries'], files={'entries/' + 'sub/' * 12 + 'note.txt': 'deep sample\n',
                                             'entries/name.txt': 'another local note\n'}),
        ]
    if '--aggr' in options:
        rows.insert(0, project_case('Compare the aggregate default units with a suffix outside the documented units',
                                    'Directory aggregate unit validation', [], files=fixtures,
                                    steps=[{'argv': ['--aggr=2Q', 'sample']}, {'argv': ['--aggr=2B', 'sample']}]))
    return rows


def bounded_loop_inputs(options, turn):
    count = str(turn % 4 + 2)
    command = 'printf "record:%s item:%s\\n" "$COUNT" "$ITEM"'
    modes = {
        '--summary': [], '--only-last': [], '--count-by': ['0.5' if turn % 2 else '2'],
        '--offset': [str(turn % 5)], '--for': ['map,ink,paper'], '--until-contains': ['record:'],
        '--until-match': ['^record:'], '--until-same': [], '--until-success': [], '--until-changes': [],
    }
    rows = [project_case('Run a bounded local command repeatedly', 'Loop iteration count',
                         ['--num', count, '--', command])]
    for flag, operands in modes.items():
        if flag not in options:
            continue
        cap = [] if flag == '--for' else ['--num', count]
        child = 'printf "unchanged\\n"' if flag == '--until-same' else command
        rows.append(project_case('Run a bounded loop with ' + flag, 'Loop option ' + flag,
                                 [*cap, flag, *operands, '--', child]))
    rows.append(project_case('Preserve nonzero child status in a bounded loop', 'Loop child status',
                             ['--num', '2', '--', 'printf "local record\\n"; exit 2']))
    if {'--stdin', '--summary'} <= options.keys():
        rows.append(project_case('Supply one bounded iteration per input record', 'Loop standard input',
                                 ['--stdin', '--summary', '--', command], stdin='blue\ntwo words\nred\n'))
    if '--for' in options:
        records = ('map,ink,paper', 'two words', 'first line\nsecond line')
        rows.append(project_case('Iterate over documented input separators', 'Loop item separators',
                                 ['--for', records[turn % len(records)], '--', command]))
    if '--until-error' in options:
        code = 'any' if turn % 2 else '2'
        rows.append(project_case('Stop on a matching child exit status', 'Loop exit conditions',
                                 ['--num', '3', '--until-error', code, '--summary', '--',
                                  'printf "%s\\n" "$ACTUALCOUNT"; exit "$ACTUALCOUNT"']))
        rows.insert(0, project_case('Stop on a specific child code before all planned iterations',
                                    'Loop exact child status', ['--num', '4', '--until-error', '7',
                                                                '--summary', '--', 'printf "sample\\n"; exit 7']))
    if options.get('--until-fail') == [()]:
        rows.append(project_case('Stop after the first nonzero child status', 'Loop child failure',
                                 ['--num', '3', '--until-fail', '--summary', '--', 'printf "sample\\n"; exit 2']))
    if options.get('--summary') == [()]:
        rows.append(project_case('Summarize a local child that terminates on its own signal',
                                 'Loop child signal status', ['--num', '1', '--summary', '--', 'kill -TERM $$']))
    if '--for-duration' in options:
        duration = ['--for-duration', '0us']
        if turn % 2 == 0 and options.get('--error-duration') == [()]:
            duration.append('--error-duration')
        rows.append(project_case('Reach an immediate iteration deadline', 'Loop duration limit',
                                 ['--num', '2', *duration, '--summary', '--', command]))
        rows.insert(0, project_case('Finish a fixed run before its duration limit',
                                    'Loop duration permits iteration',
                                    ['--num', '2', '--for-duration', '2s', '--summary', '--', command]))
    if '--until-changes' in options:
        rows.insert(0, project_case('Continue when successive child outputs are equal',
                                    'Loop unchanged output under change condition',
                                    ['--num', '3', '--until-changes', '--summary', '--', 'printf "same\\n"']))
    if '--until-time' in options:
        timestamp = '2020-01-01T00:00:00Z' if turn % 2 else '2099-01-01T00:00:00Z'
        rows.append(project_case('Compare the cutoff time with a bounded run', 'Loop time limit',
                                 ['--num', '2', '--until-time', timestamp, '--summary', '--', command]))
    if '--every' in options and turn % 2 == 0:
        rows.append(project_case('Apply a short interval to two iterations', 'Loop repeat interval',
                                 ['--num', '2', '--every', '25ms', '--count-by', '1.25e-1', '--', command]))
    return rows


def scanner_inputs(options, turn):
    fixture = 'EVAL_SAMPLE_%d' % (41 + turn % 4)
    files = {'src/example.txt': f'name: fixture, marker: {fixture}\n', 'neutral.txt': 'no test marker here\n'}
    if '--additional-pattern' not in options:
        return []
    pattern = ['--additional-pattern', r'EVAL_SAMPLE_[0-9]+']
    rows = [
        project_case('Report a failed output write for a synthetic finding', 'Scanner output errors',
                     [], files=files,
                     steps=[{'argv': [*pattern, 'src/example.txt'], 'stdout': 'full_device'}]),
        project_case('Report a synthetic marker in a local text file', 'Synthetic marker detection',
                     [*pattern, 'src/example.txt'], files=files),
        project_case('Compare a mock finding with a clean file', 'Directory scanner contrast', [], files=files,
                     steps=[{'argv': [*pattern, 'src/example.txt']}, {'argv': [*pattern, 'neutral.txt']}]),
        project_case('Search a small source tree', 'Directory scanner input', [*pattern, '.'], files=files),
    ]
    if options.get('--install-pre-commit') == [()]:
        rows.append(project_case('Install the documented hook in a disposable local repository', 'Local Git hook',
                                 [], git_history=['start sample', 'add fixture'],
                                 steps=[{'argv': ['--install-pre-commit']}], watch={'.git/hooks/pre-commit': 'content'}))
    matches = {'src/example.txt': f'first {fixture}, second EVAL_SAMPLE_88\n',
               'ignored.txt': f'note {fixture}\n', '.secretsignore': 'ignored.txt\n'}
    rows.append(project_case('Scan a local source tree with a sample ignore file', 'Scanner repository exclusions',
                             [*pattern, '.'], git_history=['create source tree', 'add local sample'],
                             files=matches))
    if options.get('--strict-ignore') == [()]:
        rows.append(project_case('Apply the documented ignore policy to an explicit file operand',
                                 'Scanner explicit ignore policy', [],
                                 files=matches, steps=[{'argv': [*pattern, 'ignored.txt']},
                                                       {'argv': [*pattern, '--strict-ignore', 'ignored.txt']}]))
    if options.get('--only-matching') == [()]:
        rows.append(project_case('Show just the two synthetic sample matches', 'Scanner match output',
                                 [*pattern, '--only-matching', 'src/example.txt'], files=matches))
    extra = {'other.txt': f'data {fixture}\ncomment EVAL_OTHER_18\n',
             'src/sample.log': f'synthetic marker {fixture}\n',
             '.gitignore': '*.log\n'}
    rows.append(project_case('Apply two local text patterns while respecting ignored files',
                             'Scanner combined pattern rules', [*pattern, '--additional-pattern', r'EVAL_OTHER_[0-9]+', '.'],
                             git_history=['open sample repo', 'record policy'], files=extra))
    rows.extend([
        project_case('Report that a local source file is missing', 'Scanner missing path',
                     [*pattern, 'absent.txt']),
        project_case('Report an invalid user-defined pattern', 'Scanner pattern syntax',
                     ['--additional-pattern', '[', 'src/example.txt'], files=matches),
        project_case('Compare results with an explicitly configured sample ignore entry', 'Scanner ignore configuration',
                     [], files={'src/example.txt': f'first {fixture}\nsecond EVAL_SAMPLE_88\n',
                                '.secretsignore': f'[secrets]\n{fixture}\n'},
                     steps=[{'argv': [*pattern, 'src/example.txt']}]),
    ])
    combined_ignore = {'src/example.txt': f'sample {fixture}\nsecond EVAL_SAMPLE_88\n',
                       'ignored/deep/sample.txt': 'local EVAL_SAMPLE_88\n',
                       '.secretsignore': f'ignored/\n[secrets]\n# local sample\n{fixture}\n'}
    rows.append(project_case('Apply both file and sample-entry rules from one local configuration',
                             'Scanner combined ignore configuration', [*pattern, 'src/example.txt'],
                             files=combined_ignore))
    if options.get('--strict-ignore') == [()]:
        rows.append(project_case('Check an explicit local path beneath an ignored directory',
                                 'Scanner excluded directory ancestry', [], files=combined_ignore,
                                 steps=[{'argv': [*pattern, 'ignored/deep/sample.txt']},
                                        {'argv': [*pattern, '--strict-ignore', 'ignored/deep/sample.txt']}]))
    comments = {'sample.txt': f'{fixture} # pragma: allowlist secret\nsecond EVAL_SAMPLE_88\n'}
    rows.append(project_case('Check a documented per-line annotation using synthetic markers',
                             'Scanner local allowlist annotation', [*pattern, 'sample.txt'], files=comments))
    if options.get('--install-pre-commit') == [()]:
        rows.append(project_case('Reinstall the scanner hook in a disposable Git repository', 'Scanner hook repeatability',
                                 [], git_history=['create project', 'add sample'],
                                 steps=[{'argv': ['--install-pre-commit']}, {'argv': ['--install-pre-commit']}],
                                 watch={'.git/hooks/pre-commit': 'content'}))
        hooks = (
            ('.git/hooks/pre-commit', '#!/bin/sh\n# existing local hook\n', '.git/hooks/pre-commit'),
            ('.git/pre-commit.d/other', '# independent local hook\n', '.git/pre-commit.d/ripsecrets'),
        )
        for initial, body, target in hooks:
            rows.append(project_case('Install alongside an existing synthetic hook', 'Scanner existing hooks',
                                     [], files={initial: body}, watch={target: 'content'},
                                     steps=[{'argv': ['--install-pre-commit']}, {'argv': ['--install-pre-commit']}]))
        for flag in ('--strict-ignore', '--only-matching'):
            if options.get(flag) == [()]:
                rows.append(project_case('Report conflicting options for installing a hook', 'Scanner hook validation',
                                         ['--install-pre-commit', flag]))
    digest = hashlib.sha256(f'synthetic scanner sample {turn % 5}'.encode()).digest()
    alphanumeric = ''.join('0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'[value % 36] for value in digest)
    candidate = (digest.hex(), base64.b64encode(digest).decode(), alphanumeric, 'A' * 32)
    for value in candidate:
        control = digest.hex() if value == 'A' * 32 else 'ordinary sample text'
        files = {'sample.conf': f'token = "{value}"\n', 'control.conf': f'token = "{control}"\n'}
        rows.append(project_case('Check a deliberately synthetic value with the default scanner rules',
                                 'Scanner default classification', [], files=files,
                                 steps=[{'argv': ['sample.conf']}, {'argv': ['control.conf']}]))
    return rows


def batch_rename_inputs(options, turn):
    if not {'--dir', '--regex'} <= options.keys():
        return []
    names = ('item-2.txt', 'item-11.txt', 'item-1.txt', 'leave.log')
    files = {'rename/' + name: f'local item {i}\n' for i, name in enumerate(names)}
    configurations = ((r'item-(\d+)\.txt', 'doc-{1}.txt'), (r'item-(\d+)\.txt', 'part-{1}'),
                      (r'(?i)item-(\d+)\.txt', 'result-{1}.log'), (r'item-(\d+)\.txt', 'new/doc-{1}.txt'))
    rows = []
    for pattern, destination in configurations:
        flags = ['--mkdir'] if '/' in destination and '--mkdir' in options else []
        invocation = ['--dir', 'rename', *flags, '--regex', pattern, destination]
        watch = dict.fromkeys([*(f'rename/{name}' for name in names),
                               'rename/' + destination.format('item-2', '2')], 'content')
        rows.append(project_case('Apply a rename expression to a disposable directory', 'Batch rename outcomes',
                                 [], files=files, steps=[{'argv':invocation}], watch=watch))
        if '--test' in options:
            rows.append(project_case('Preview a rename, then record local file changes', 'Batch rename preview and apply',
                                     [], files=files, steps=[{'argv':['--test', *invocation]},
                                                            {'argv':invocation}], watch=watch))
    if '--sort' in options and '--test' in options:
        sort = ('asc', 'desc')[turn % 2]
        rows.append(project_case('Preview the natural ordering of numbered documents', 'Batch rename natural order',
                                 ['--test', '--sort', sort, '--dir', 'rename', 'document-{}'], files=files))
    return rows


def game_process_inputs(options, turn):
    if not {'-s', '--noreplay', '--dimensions'} <= options.keys():
        return []
    bot = ('import sys\n'
           'for _ in range(4):\n'
           '    if not sys.stdin.readline():\n'
           '        raise SystemExit\n'
           'print(sys.argv[1], flush=True)\n'
           'for record in sys.stdin:\n'
           '    print("0 0 0" if len(sys.argv) > 2 else "", flush=True)\n')
    rows = []
    for index, (width, height) in enumerate(((20, 20), (20, 25), (25, 20))):
        init = ['-r', '-q', '-s', str(11 + turn % 5 + index), '-d', f'{width} {height}']
        commands = ['python3 fixture.py SampleOne', 'python3 fixture.py SampleTwo']
        if index == 1:
            commands = commands[:1]
        rows.append(project_case('Run a fixed local game with empty bot responses', 'Local game process protocol',
                                 [], files={'fixture.py': bot},
                                 steps=[{'argv': [*init, *commands], 'timeout_seconds': 12}]))
        if index == 0 and '--override' in options:
            rows.append(project_case('Use documented display names for the two local fixtures', 'Local game display names',
                                     [], files={'fixture.py':bot}, steps=[{'argv': [*init, '-o',
                                         commands[0], 'First', commands[1], 'Second'], 'timeout_seconds': 12}]))
        if '-i' in options:
            map_seed = 21 + turn % 4 + index
            with_replay = ['-q', '-s', str(map_seed), '-d', f'{width} {height}', '-i', 'record']
            clip = f'946684800-{map_seed}.hlt'
            rows.append(project_case('Capture the replay written by a seeded local game', 'Local game replay files',
                                     [], files={'fixture.py': bot}, fixed_epoch=946684800,
                                     filesystem={'record': {'kind':'directory'}},
                                     steps=[{'argv': [*with_replay, 'python3 fixture.py SampleOne stationary',
                                                      'python3 fixture.py SampleTwo'], 'timeout_seconds': 12}],
                                     watch={f'record/{clip}':'content', f'record/Replays/{clip}':'content'}))
    participant = '''import sys

identity = int(input())
width, height = map(int, input().split())
input()
input()
print(sys.argv[1], flush=True)
direction = int(sys.argv[2])
for turn, frame in enumerate(sys.stdin):
    cells = []
    index = 0
    start = 0
    fields = list(map(int, frame.split()))
    while start < width * height:
        count, owner = fields[index:index + 2]
        index += 2
        if owner == identity and len(cells) < 3:
            cells.extend(range(start, min(start + count, start + 3 - len(cells))))
        start += count
    moves = [f"{cell % width} {cell // width} {(direction + turn % 2 - 1) % 4 + 1}" for cell in cells]
    print(" ".join(moves), flush=True)
'''
    for index, (one, two) in enumerate(((1, 3), (2, 4), (4, 2))):
        args = ['-r', '-s', str(9 + turn % 3 + index), '-d', ('20 20', '20 25', '25 20')[index]]
        if index:
            args.insert(0, '-q')
        rows.insert(0, project_case('Observe a seeded match with simple local movement responses',
                                   'Local game movement responses', [], files={'participant.py':participant},
                                   steps=[{'argv':[*args, f'python3 participant.py First {one}',
                                                   f'python3 participant.py Second {two}'], 'timeout_seconds':12}],
                                   fixed_epoch=946684800))
    return rows


def project_inputs(docs, help_text, options, turn):
    description = '\n'.join([*docs.values(), help_text])
    rows = []
    if re.search(r'\bgit\b', description, re.I) and re.search(r'\bchangelog\b', description, re.I):
        rows.extend(git_inputs(options, turn))
    if re.search(r'\b(?:shell\s*scripts?|shellcheck)\b', description, re.I):
        rows.extend(shell_text_inputs(options, turn))
    if re.search(r'\b(?:disk|file system|filesystem)\s+(?:space|usage)\b', description, re.I):
        rows.extend(disk_inputs(options, turn))
    if {'--num', '--count-by'} <= options.keys() and re.search(r'\b(?:loop|repeat)\w*\b', description, re.I):
        rows.extend(bounded_loop_inputs(options, turn))
    if re.search(r'\bsearch source files\b', description, re.I) and '--additional-pattern' in options:
        rows.extend(scanner_inputs(options, turn))
    if re.search(r'\bbatch rename\b', description, re.I):
        rows.extend(batch_rename_inputs(options, turn))
    if 'Game Environment' in description and 'start commands for bots' in description.lower():
        rows.extend(game_process_inputs(options, turn))
    return rows
