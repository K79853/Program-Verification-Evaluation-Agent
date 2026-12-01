"""Synthesize bounded structured inputs from public CLI examples."""
import csv
from datetime import datetime, timedelta
import io
import json
from itertools import combinations
import re
import tarfile


RFC3339 = re.compile(r'\d{4}-\d{2}-\d{2}T\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)')


def input_case(name, family, argv, *, data='', files=None):
    return {'name': name, 'category': family, 'argv': argv, 'stdin': data, 'files': files or {},
            '_provenance': {'kind': 'generated', 'input_family': family}}


def html_selector_inputs(description, options, turn):
    if not re.search(r'\bCSS selectors?\b', description, re.I):
        return []
    html = ('<!doctype html>\n<html><head><title>Example &amp; neighbors</title></head><body>'
            '<main id="catalog">\n <!-- local catalog -->\n <article class="featured"><a href="/books">Book &amp; Map</a>'
            '<span class="note">New</span></article><article class="regular" data-count="7">'
            '<a href="second.html">Café</a><a href="#details">Details</a></article>'
            '</main><footer>Footer</footer></body></html>\n')
    selectors = ('article', '#catalog .featured a', 'article[data-count="7"]', 'article + article',
                 'a[href^="/"]', 'main > article:nth-of-type(2) a:first-child', ':root',
                 'article:last-of-type', 'article:not(.regular)', 'main, footer', '.missing', '[')
    offset = turn * 3 % len(selectors)
    rows = [input_case('Select ' + selector, 'HTML selectors', [selector], data=html)
            for selector in (selectors[offset:] + selectors[:offset])[:4]]
    modes = {
        '--text': [], '--attribute': ['href'], '--pretty': [],
    }
    for flag, operands in modes.items():
        if flag in options:
            rows.append(input_case('HTML output ' + flag, 'HTML output ' + flag, [flag, *operands, 'a'],
                                   data=html))
    if '--filename' in options:
        rows.append(input_case('Read HTML from a file', 'HTML input file', ['--filename', 'catalog.html', 'a'],
                               files={'catalog.html': html}))
    if '--base' in options or '--detect-base' in options:
        base_url = 'https://example.invalid/catalog/'
        markup = ('<head>{base}<link href="../theme.css"></head><body><a>Label</a>'
                  '<a href="chapters/one.html">Chapter</a><a href="////assets/sample">Asset</a>'
                  '<a href="//[invalid]">Invalid link</a><map><area href="#catalog"></map></body>')
        base_tags = ('<base href="https://example.org/detected/">', '<base>', '<base href="relative/">')
        base_tag = base_tags[turn % len(base_tags)]
        selector = 'a, link, area, map'
        if '--base' in options:
            rows.append(input_case('Resolve links and local fragments against an explicit base', 'HTML base URL',
                                   ['--base', base_url, selector], data=markup.format(base='')))
        if '--detect-base' in options:
            rows.append(input_case('Resolve links with a detected document base', 'HTML detected base',
                                   ['--detect-base', selector], data=markup.format(base=base_tag)))
            if '--base' in options:
                rows.append(input_case('Use explicit base when the document base is absent or invalid',
                                       'HTML base precedence', ['--detect-base', '--base', base_url, selector],
                                       data=markup.format(base=base_tag)))
    if options.get('--text') == [()] and options.get('--ignore-whitespace') == [()]:
        rows.append(input_case('Extract selected text with whitespace-only nodes removed', 'HTML text whitespace',
                               ['--text', '--ignore-whitespace', 'main'], data=html))
    if options.get('--pretty') == [()]:
        rows.append(input_case('Pretty-print comments and mixed text', 'HTML pretty serialization',
                               ['--pretty', 'main'], data=html))
    if '--remove-nodes' in options:
        rows.append(input_case('Remove a nested note from a selected region', 'HTML node removal',
                               ['--remove-nodes', '.note', 'article'], data=html))
    if '--output' in options:
        rows.append(input_case('Write selected text or HTML to a local file', 'HTML output file',
                               ['--output', 'result.html', 'main'], data=html))
    if turn % 4 == 0:
        rows.append(input_case('Recover an omitted closing tag', 'HTML parser recovery', ['p'],
                               data='<title>Broken example</title><p>First<p>Second &amp; third'))
    return rows


def sql_table_inputs(description, options, turn, source_options=()):
    if not re.search(r'\bSQL\b', description, re.I) or not re.search(r'\bFROM\s*\{\}', description, re.I):
        return []

    def documented(flag):
        return flag in options or flag in source_options or bool(
            re.search(r'(?<![\w-])' + re.escape(flag) + r'(?![\w-])', description))
    datasets = {
        'table.csv': 'name,price,category\nAda,4,book\nLin,7,pen\nGrace,1,book\n',
        'table.json': '[{"name":"Ada","price":4,"category":"book"},{"name":"Lin","price":7,"category":"pen"}]\n',
        'table.ndjson': '{"name":"Ada","price":4,"category":"book"}\n{"name":"Lin","price":7,"category":"pen"}\n',
    }
    queries = ('SELECT name FROM {} WHERE price >= 4 ORDER BY name', 'SELECT count(*) AS total FROM {}',
               'SELECT category, avg(price) AS mean FROM {} GROUP BY category ORDER BY category',
               'SELECT * FROM {} ORDER BY price DESC LIMIT 1', 'SELECT price + 2 AS new_price FROM {}',
               'SELECT name FROM {} WHERE name LIKE \'L%\'', 'SELECT missing_column FROM {}')
    rows = []
    for index, (path, dataset) in enumerate(datasets.items()):
        query = queries[(turn + index) % len(queries)]
        rows.append(input_case(f'Query {path}', f'SQL {path.split(".")[-1]} input', [path, query],
                               files={path: dataset}))
        if documented('--pretty'):
            rows.append(input_case(f'Format query output from {path}', 'SQL output presentation',
                                   ['--pretty', path, query], files={path: dataset}))
    if documented('-s'):
        rows.append(input_case('Query CSV streamed from stdin', 'SQL standard input',
                               ['-s', 'csv', queries[turn % len(queries)]], data=datasets['table.csv']))
    if documented('-f'):
        rows.append(input_case('Read a query from a file', 'SQL query file', ['table.csv', '-f', 'query.sql'],
                               files={'table.csv': datasets['table.csv'], 'query.sql': queries[turn % len(queries)]}))
    csv = {'table.csv': datasets['table.csv']}
    structured = {'collection.json': json.dumps({'active': {'items': [
        {'label': 'map', 'scores': [2, 7]}, {'label': 'note', 'scores': [3], 'extra': None},
    ]}})}
    nested = {'records.json': json.dumps([
        {'name': 'map', 'attributes': {'color': 'blue'}, 'scores': [2, 7], 'visible': True},
        {'name': 'note', 'attributes': None, 'scores': [], 'visible': False},
    ])}
    rows.extend([
        input_case('Convert a local table without an explicit query', 'SQL direct conversion', ['table.csv'], files=csv),
        input_case('Query records at a nested JSON location', 'SQL nested source',
                   ['collection.json', 'SELECT label, scores->0 AS score FROM {"active.items"}'], files=structured),
        input_case('Join two local tables', 'SQL query join',
                   ['table.csv', 'prices.csv', 'SELECT a.name, b.rank FROM {0} a JOIN {1} b ON a.name=b.name ORDER BY b.rank'],
                   files={**csv, 'prices.csv': 'name,rank\nAda,2\nGrace,1\nNoah,3\n'}),
    ])
    if documented('--schema'):
        for flags in (['--schema'], ['--schema', '--pretty']):
            rows.append(input_case('Inspect an inferred schema for local table data', 'SQL schema output',
                                   [*flags, 'table.csv'], files=csv))
        schema = input_case('Emit the inferred schema for nested rows as JSON', 'SQL nested schema',
                            ['--schema', 'records.json'], files=nested)
        schema.update(workspace_paths=True, environment={'TMPDIR': '.'})
        rows.append(schema)
    if documented('--pretty'):
        rows.extend([
            input_case('Render a table without an explicit query', 'SQL direct pretty conversion',
                       ['--pretty', 'table.csv'], files=csv),
            input_case('Render an empty query result', 'SQL empty table',
                       ['--pretty', 'table.csv', 'SELECT name FROM {} WHERE price > 100'], files=csv),
            input_case('Format object, array, null and boolean cells', 'SQL complex table output',
                       ['--pretty', 'records.json'], files=nested),
        ])
    if documented('--convert-numbers'):
        rows.append(input_case('Convert numeric text before a local query', 'SQL numeric conversion',
                               ['--convert-numbers', 'table.csv', 'SELECT sum(price) AS total FROM {}'], files=csv))
    if documented('--no-sqlite-writer'):
        rows.append(input_case('Use the documented alternate local writer', 'SQL writer selection',
                               ['--no-sqlite-writer', 'table.csv', 'SELECT count(*) AS total FROM {}'], files=csv))
        rows.append(input_case('Select a nested table using its file index and object path', 'SQL explicit table path',
                               ['--no-sqlite-writer', 'collection.json', 'SELECT label FROM {0, "active.items"}'],
                               files=structured))
    if documented('--cache'):
        rows.append({'name': 'Run two queries on the same cached local table', 'category': 'SQL cache reuse',
                     'steps': [{'argv': ['--cache', 'table.csv', query]} for query in queries[:2]], 'files': csv,
                     'environment': {'TMPDIR': '.'},
                     '_provenance': {'kind': 'generated', 'input_family': 'local SQL cache'}})
    if documented('--cache-file'):
        query = 'SELECT count(*) FROM {}'
        rows.append({'name': 'Report the cache path after a local query', 'category': 'SQL cache path',
                     'steps': [{'argv': ['--cache', 'table.csv', query]},
                               {'argv': ['--cache-file', 'table.csv', query]}],
                     'files': csv, 'workspace_paths': True, 'environment': {'TMPDIR': '.'},
                     '_provenance': {'kind': 'generated', 'input_family': 'local SQL cache'}})
    if documented('--interactive'):
        rows.append(input_case('Run a bounded SELECT through the SQL prompt', 'SQL interactive query',
                               ['--interactive', 'table.csv'], data='\nSELECT count(*) FROM {};\nexit\n',
                               files=csv))
    for flag, expected in [('-s', 'a standard input format'), ('-f', 'a query filename')]:
        if documented(flag):
            rows.append(input_case('Report that ' + expected + ' is required', 'SQL missing option operand',
                                   ['table.csv', flag], files=csv))
    batch = 'row_id,kind\n' + ''.join(f'{i},sample\n' for i in range(101 + turn % 3))
    rows.extend([
        input_case('Keep every row across a multi-batch CSV import', 'SQL batch import',
                   ['batch.csv', 'SELECT count(*) AS total, max(CAST(row_id AS INTEGER)) AS last_id FROM {}'],
                   files={'batch.csv': batch}),
        input_case('Report colliding column names in the local SQL engine', 'SQL column validation',
                   ['columns.csv', 'SELECT * FROM {}'], files={'columns.csv': 'name,NAME\nfirst,second\n'}),
    ])
    if documented('--verbose'):
        rows.append(input_case('Read command usage with diagnostics enabled', 'SQL diagnostic option',
                               ['--verbose', '--help']))
    if documented('--schema'):
        projected = input_case('Emit a schema for a projected field from nested rows', 'SQL projected schema',
                               ['--schema', 'records.json', 'SELECT name FROM {}'], files=nested)
        projected.update(workspace_paths=True, environment={'TMPDIR': '.'})
        rows.insert(0, projected)
    rows.insert(1, input_case('Count a fixed collection that spans two import batches', 'SQL fixed batch boundary',
                              ['batch.csv', 'SELECT count(*) AS total FROM {}'],
                              files={'batch.csv': 'i,color\n' + ''.join(f'{n},blue\n' for n in range(147))}))
    rows.insert(2, {'name': 'Handle a downstream destination that refuses output',
                    'category': 'SQL output errors', 'files': csv,
                    'steps': [{'argv': ['table.csv'], 'stdout': 'full_device'}],
                    '_provenance': {'kind': 'generated', 'input_family': 'unavailable output'}})
    rows[3:3] = [
        input_case('Report the query outcome when a JSON row has no fields', 'SQL empty row',
                   ['empty.json', 'SELECT * FROM {}'], files={'empty.json': '[{}]'}),
        input_case('Handle a quoted column name in a local record', 'SQL escaped column name',
                   ['quotes.json', 'SELECT * FROM {}'],
                   files={'quotes.json': json.dumps([{'Total "tax"': 5}])}),
        input_case('Handle column names that differ only in case', 'SQL column case',
                   ['case.json', 'SELECT * FROM {}'], files={'case.json': '[{"City":"A","city":"B"}]'}),
    ]
    return rows


def data_format_inputs(docs, help_text, options, turn, source_options=()):
    description = '\n'.join([*docs.values(), help_text])
    documented = list(dict.fromkeys(re.findall(
        r'(?im)^\s*(-[a-z]{1,2})(?:,\s*-[a-z])?\s+=\s+'
        r'(YAML|TOML|JSON|HCL)\s+to\s+(YAML|TOML|JSON|HCL)\b', description)))
    data = {
        'YAML': ('title: Café\nvalue: 7\nvalid: true\nlist: [one, two]\n', 'a: &base {name: test}\nb: {<<: *base}\n',
                 'numbers: [0, -5, 2.5]\nescape: "<book>"\n', '# empty document\n', 'key: [unclosed\n'),
        'TOML': ('name = "Café"\ncount = 7\n[inner]\nvalid = true\n',
                 '[[items]]\nname = "one"\n[[items]]\nname = "two"\n',
                 'when = 2020-05-09T12:00:00Z\nratio = 0.25\n', '# empty document\n', 'key = [unclosed\n'),
        'JSON': ('{ "title": "Café", "count": 7, "values": [1, 3, 5] }\n',
                 '{ "map": { "a": true, "b": false }, "items": [] }\n',
                 '{ "escaped": "<book>", "amount": 3.75, "missing": null }\n', '{}\n', '{"broken":\n'),
        'HCL': ('title = "Café"\ncount = 7\n', 'group "one" {\n  label = "sample"\n}\n',
                'list = [1, 2, 3]\nvalid = true\n', '# empty document\n', 'key = [unclosed\n'),
    }
    rows = []
    if documented:
        offset = turn * 5 % len(documented)
        for flag, source, destination in (documented[offset:] + documented[:offset])[:8]:
            label = f'{source} to {destination}'
            rows.append(input_case('Convert ' + label, 'Convert ' + label, [flag],
                                   data=data[source.upper()][turn % len(data[source.upper()])]))
        float_records = ('small: .nan\npositive: .inf\nnegative: -.inf\n',
                         'small: "NaN"\npositive: "+Inf"\nnegative: "-Inf"\n',
                         '.nan: sample\n+1.5: decimal\nfalse: disabled\n')
        yaml = float_records[turn % len(float_records)]
        toml = ('missing = nan\nupper = inf\nlower = -inf\n',
                'string_number = "nan"\nnullable = "NaN"\n',
                'list = [{label = "early", score = 1}, {label = "late", score = 2}]\n')
        if re.search(r'(?m)^\s*-n\s+.*NaN', description):
            for argv, body in [('-ynj', yaml), ('-ynt', yaml), ('-yny', yaml),
                               ('-tny', toml[turn % len(toml)]), ('-tnj', toml[turn % len(toml)])]:
                rows.append(input_case('Preserve the documented floating-point representation', 'Conversion special floats',
                                       [argv], data=body))
            rows.append(input_case('Compare default floating-point substitutions', 'Conversion default floats',
                                   ['-ty'], data=toml[turn % len(toml)]))
        if re.search(r'(?m)^\s*-k\s+.*keys', description):
            rows.extend([
                input_case('Restore typed keys in YAML output', 'Conversion typed YAML keys', ['-jky'],
                           data='{"false":"disabled","7":"seven","[1,2]":"pair","{\\"key\\":1}":"mapping","null":null}'),
                input_case('Round-trip typed YAML keys', 'Conversion typed YAML keys', ['-yky'], data=yaml),
            ])
        rows.extend([
            input_case('Expand sequence and scalar aliases', 'Conversion YAML aliases', ['-yj'],
                       data='a: &seq [1, 4]\nb: [*seq, 8]\nc: &label café\nd: *label\n'),
            input_case('Merge mappings in sequence order', 'Conversion YAML merge',
                       ['-yy'], data='a: &one {name: one, extra: yes}\nb: &two {name: two}\nall: {<<: [*one, *two]}\n'),
            input_case('Emit nested tables with arrays and mixed values', 'Conversion TOML nested tables',
                       ['-tj'], data=toml[2] + '[table.local]\nname = "entry"\n'),
            input_case('Encode or reject a null value in TOML', 'Conversion null behavior',
                       ['-jt'], data='{"label":"sample","empty":null,"items":[0,null,9]}'),
            input_case('Compare conversion of repeated HCL object labels', 'Conversion repeated HCL blocks',
                       ['-cj'], data='group "one" { x = 1 }\ngroup "two" { x = 4 }\ngroup "one" { y = 7 }\n'),
            input_case('Convert two differently ordered HCL collections', 'Conversion HCL object collections',
                       ['-cy'], data='first = [{a=1}, {b=2}]\nsecond = {z=3, a=1}\n'),
            input_case('Report a merge target with an incompatible scalar type', 'Conversion YAML merge validation',
                       ['-yj'], data='first: &value 7\nsecond: {<<: *value}\n'),
            input_case('Serialize a mapping with numeric and compound keys', 'Conversion YAML key format',
                       ['-yy'], data='1: first\n1.25: decimal\n? [3, 5]\n: pair\n'),
            input_case('Handle an empty input document', 'Conversion empty stream',
                       [('-yj', '-tj', '-jj', '-cj')[turn % 4]], data='\n'),
            input_case('Keep a whole-valued float distinct from an integer', 'Conversion whole-number floats',
                       ['-ty'], data='whole = 7.0\nfraction = 4.5\ninteger = 7\n'),
            input_case('Merge a mapping after explicit field values', 'Conversion merge precedence',
                       ['-yj'], data='base: &base {label: local, value: 8}\n'
                                    'entry: {keep: this, label: discard, <<: *base}\n'),
            input_case('Handle an invalid sequence of merge targets', 'Conversion YAML merge validation',
                       ['-yy'], data='document: {<<: [scalar]}\n'),
            input_case('Serialize a table with more than twenty-six columns', 'Conversion wide records',
                       ['-jt'], data=json.dumps({'columns': {f'field_{n:02d}': n for n in range(30)}})),
        ])
    return (rows + html_selector_inputs(description, options, turn) + sql_table_inputs(description, options, turn, source_options)
            + metric_inputs(description, options, turn) + extraction_inputs(description, options, turn))


def metric_inputs(description, options, turn):
    if not re.search(r'\bexpvar\b', description, re.I) or not re.search(r'\bplot\b|\bgraph\b', description, re.I):
        return []
    names = ('metrics.active', 'metrics.active+metrics.waiting', 'counter:metrics.total',
             'marker:metrics.updated', 'counter:metrics.active+metrics.waiting', 'missing.field')
    shape = names[turn % len(names)]
    data = encode_json([{'metrics': {'active': i, 'waiting': 6 - i, 'total': 10 + i * i, 'updated': i % 2}}
                        for i in range(5)])
    rows = [input_case(f'Plot local metric {shape}', 'JSON metric stream', [shape], data=data),
            input_case('Plot a JSON stream with a malformed final record', 'JSON metric errors', [shape],
                       data=data + '{"metrics":\n')]
    if re.search(r'\biTerm2\b', description, re.I):
        for row in rows:
            row['terminal_graphics'] = 'iterm2'
        for protocol, advertised in [('kitty', 'kitty'), ('sixel', 'sixel'), ('vt240', 'sixel')]:
            if re.search(r'\b' + advertised + r'\b', description, re.I):
                graphic = input_case('Plot readings with ' + protocol, 'Graphics terminal ' + protocol,
                                     ['metrics.active', 'counter:metrics.total'], data=data)
                graphic['terminal_graphics'] = protocol
                rows.append(graphic)
        for argv, term in (([], 'xterm-256color'), (['metrics.active'], 'screen'), (['unknown:metrics.active'], 'xterm-256color')):
            usage = input_case('Handle an unsupported plot invocation', 'Graphics plot validation', argv, data=data)
            usage['terminal_graphics'] = {'protocol': 'iterm2', 'term': term}
            rows.append(usage)
        if {'-url', '-interval'} <= options.keys():
            field = ('count', 'label', 'counter:count')[turn % 3]
            for extent in ([], ['-rows', '2']):
                row = input_case('Render a measurement polled from the local HTTP fixture', 'Graphics polled metrics',
                                 ['-url', 'http://127.0.0.1:18088/sample', '-interval', '100ms', *extent, field])
                row.update(terminal_graphics={'protocol': 'iterm2', 'first_image': True}, loopback_http=True)
                rows.append(row)
        if '-rows' in options:
            limited = input_case('Render a finite input stream using two display rows', 'Graphics fixed height',
                                 ['-rows', '2', 'metrics.active'], data=data)
            limited['terminal_graphics'] = 'iterm2'
            rows.append(limited)
    return rows


def extraction_inputs(description, options, turn):
    if not re.search(r'extract\w*[^\n]{0,100}(?:IP.{0,4}addresses|email addresses)', description, re.I):
        return []
    values = ('host=192.0.2.41\n', 'host=2001:db8::3\n', 'lookup=person@example.org\n',
              'link=https://example.org/help\n', 'local interface=02:00:00:00:00:11\n',
              'item=local-notes.txt\n')
    data = ''.join(values)
    flags = [flag for flag, operands in options.items() if operands == [()] and re.fullmatch(
        r'--?(?:ip|ips|ipv4|ipv6|ip-addr|ipv6-addr|email|emails|domain|url|mac|mac-addr|files|[iml])', flag, re.I)]
    cases = [input_case('Find an ordinary value in synthetic text', 'Text value extraction', [],
                        data=values[turn % len(values)])]
    for flag in flags:
        variants = ['--clean', '--line'] if turn % 2 else ['--suppress']
        modes = [mode for mode in variants if options.get(mode) == [()]]
        cases.append(input_case('Extract structured text with ' + flag, 'Text extraction ' + flag,
                                [flag, *modes], data=data))
    if '--directory' in options:
        select = ['--email', '--display', '--line'] if {'--email', '--display', '--line'} <= options.keys() else []
        cases.append(input_case('Scan a synthetic document directory', 'Text extraction directory',
                                ['--directory', 'documents', *select],
                                files={'documents/contacts.txt': 'helper@example.org\nno contact here\n'}))
    file_flag = next((flag for flag in ('--file', '-f') if flag in options), None)
    if file_flag:
        cases.append(input_case('Scan a local synthetic text file', 'Text extraction file',
                                [file_flag, 'sample.txt', *(['--email'] if '--email' in options else [])],
                                files={'sample.txt': 'label=person@example.org\n'}))
        cases.append(input_case('Report a missing local input file', 'Text extraction errors',
                                [file_flag, 'missing.txt']))
    if '--email' in options:
        emails = 'lookup helper@example.org and second@example.org and helper@example.org\nskip second@example.org\n'
        modes = ('--clean', '--thorough', '--hide', '--display', '--line', '--time')
        mode = [flag for i, flag in enumerate(modes) if turn & (1 << i) and options.get(flag) == [()]]
        cases.append(input_case('Extract and format repeated matches on one line', 'Text extraction match policy',
                                ['--email', *mode], data=emails))
        if {'--filter', '--drop'} <= options.keys():
            filters = (
                ['--filter', '^lookup', '--drop', '^skip'],
                ['--clean', '--filter', 'example[.]org$', '--drop', '^second'],
                ['--clean', '--filter', 'absent$'],
            )
            cases.append(input_case('Apply a filter and a drop rule to synthetic lines', 'Text extraction filtering',
                                    ['--email', *filters[turn % len(filters)]], data=emails))
        if '--output' in options:
            result = 'result.csv' if turn % 2 else 'result.txt'
            cases.append(input_case('Write matched rows to a local output file', 'Text extraction output file',
                                    ['--email', '--output', result, *mode], data=emails))
            if file_flag and {'--hide', '--display', '--line'} <= options.keys():
                for i in range(4):
                    mask = (turn * 4 + i) % 8
                    layout = [flag for bit, flag in enumerate(('--hide', '--display', '--line')) if mask & (1 << bit)]
                    filename = 'report.csv' if turn % 2 else 'report'
                    cases.append(input_case('Write a selected extraction layout to a local file',
                                            'Text extraction column layout',
                                            ['--email', file_flag, 'sample.txt', '--output', filename, *layout],
                                            files={'sample.txt': emails}))
                    cases.append(input_case('Print a selected extraction layout', 'Text extraction terminal layout',
                                            ['--email', file_flag, 'sample.txt', *layout], files={'sample.txt': emails}))
            cases.append(input_case('Report a missing directory for a local output file', 'Text extraction output errors',
                                    ['--email', '--output', 'missing/report.csv'], data=emails))
        if options.get('--time') == [()]:
            cases.append(input_case('Report elapsed time after reading a small sample', 'Text extraction timing',
                                    ['--email', '--time'], data='contact@example.org\n'))
    if 'plugins.json' in description and '--list' in options:
        empty_config = {'plugins.json': '[]\n'}
        for case in cases:
            case['files'] = {**case['files'], **empty_config}
        plugin = [{'arg_long_name': 'fixture-label', 'help_message': 'Find a sample label',
                   'content_type': 'label', 'source_url': 'https://example.invalid/sample/',
                   'version': '1.0.0', 'regex': r'\bLABEL-[0-9]+\b'}]
        config = {'plugins.json': json.dumps(plugin)}
        listing = input_case('List the plugins defined in the local registry', 'Local regex plugin listing', ['--list'],
                             files=config if turn % 2 else empty_config)
        listing['workspace_paths'] = True
        cases.extend([listing, input_case('Match a record with a locally defined pattern', 'Local regex plugin',
                                          ['--fixture-label'], data='note LABEL-27\n', files=config)])
        missing = input_case('Report the absent local registry with its resolved location',
                             'Local regex plugin path', ['--help'])
        missing['workspace_paths'] = True
        cases.append(missing)
        if {'--add', '--remove'} <= options.keys():
            url = 'http://127.0.0.1:18088/registry'
            files = {**empty_config, 'registry.json': json.dumps(plugin)}
            service = {'fixture': 'registry.json', 'path': '/registry/main/plugins.json'}
            for action in ('--remove', '--update', '--add'):
                if action not in options:
                    continue
                cases.append({'name': 'Manage a sample pattern from a local registry',
                              'category': 'Local regex plugin ' + action,
                              'steps': [{'argv': ['--add', url]}, {'argv': [action, url]},
                                        {'argv': ['--list']}],
                              'files': files, 'watch': {'plugins.json': 'content'},
                              'loopback_http': service, 'workspace_paths': True,
                              '_provenance': {'kind': 'generated', 'input_family': 'local plugin registry'}})
            cases.append({'name': 'Use a local pattern after installation', 'category': 'Local regex plugin activation',
                          'steps': [{'argv': ['--add', url]}, {'argv': ['--fixture-label'], 'stdin': 'note LABEL-27\n'}],
                          'files': files, 'watch': {'plugins.json': 'content'}, 'loopback_http': service,
                          '_provenance': {'kind': 'generated', 'input_family': 'local plugin registry'}})
            if '--update' in options:
                cases.append({'name': 'Update the locally installed pattern source', 'category': 'Local regex registry update',
                              'steps': [{'argv': ['--add', url]}, {'argv': ['--update', 'all']}],
                              'files': files, 'watch': {'plugins.json': 'content'}, 'loopback_http': service,
                              '_provenance': {'kind': 'generated', 'input_family': 'local plugin registry'}})
                cases.append(input_case('Report a registry with no matching installed pattern',
                                        'Local regex registry errors', ['--update', url], files=empty_config))
            cases.append(input_case('Report an unavailable local pattern registry', 'Local regex registry errors',
                                    ['--add', 'http://127.0.0.1:18089/registry'], files=empty_config))
        cases.append(input_case('Report an incorrectly formatted plugin configuration', 'Local regex malformed config',
                                ['--help'], data=('y\n' if turn % 2 else 'n\n'), files={'plugins.json': '{local}'}))
    return cases


def delimited_inputs(docs, help_text, options):
    description = '\n'.join([*docs.values(), help_text])
    if not re.search(r'\b(?:csv|comma-separated)\b', description, re.I):
        return []

    def table(rows, delimiter=',', newline='\n'):
        output = io.StringIO(newline='')
        csv.writer(output, delimiter=delimiter, lineterminator=newline).writerows(rows)
        return output.getvalue()

    def case(label, data, argv=()):
        return {'name': label, 'category': label, 'argv': list(argv), 'stdin': data,
                '_provenance': {'kind': 'generated', 'input_family': 'delimited records'}}

    # Multiple data rows are necessary to observe layout between records.
    rows = [('label', 'value'), ('plain', '7'), ('with, separator', '-2'), ('東京', '0')]
    primary = table(rows)
    cases = [
        case('Delimited data rows', primary),
        case('Delimited quoted multiline fields', table([('name', 'data'), ('multi\nline', '"quoted"'), ('', '끝')], newline='\r\n')),
        case('Delimited fields with missing columns', table([('key', 'value'), ('full', 'x'), ('missing',)])),
        case('Delimited BOM and final partial line', '\ufeff' + primary.rstrip('\n')),
    ]
    for flag, entries in options.items():
        if flag == '--delimiter':
            for sep in (';', '|'):
                cases.append(case('Explicit field delimiter', table(rows, delimiter=sep), (flag, sep)))
        elif flag == '--tsv' and entries == [()]:
            cases.append(case('Tab-separated records', table(rows, delimiter='\t'), (flag,)))
        elif flag in ('--style', '--format'):
            for entry in entries[:12]:
                if len(entry) == 1 and re.fullmatch(r'[A-Za-z][\w-]{0,24}', entry[0]) and entry[0] != 'invalid':
                    cases.append(case('Delimited record presentation', primary, (flag, entry[0])))
    return cases


def json_examples(docs):
    records = []
    seen = set()
    decoder = json.JSONDecoder()
    for content in docs.values():
        for block in re.findall(r'(?ms)^\s*```(?:json)?[ \t]*\n(.*?)^\s*```', content, flags=re.I):
            remaining = block.strip()
            while remaining.startswith(('{', '[')):
                try:
                    value, remainder = decoder.raw_decode(remaining)
                except ValueError:
                    break
                entries = value if isinstance(value, list) else [value]
                for item in entries:
                    if not isinstance(item, dict):
                        continue
                    text = json.dumps(item, ensure_ascii=False, sort_keys=True)
                    if len(text.encode()) <= 2048 and text not in seen:
                        seen.add(text)
                        records.append(item)
                remaining = remaining[remainder:].lstrip()
    return records[:24]


def typed_json_records(archive, examples):
    """Fill optional JSON fields from a source schema that matches the examples."""
    if not examples:
        return []
    keys = set().union(*(record.keys() for record in examples))
    structs = []
    with tarfile.open(archive, 'r:gz') as source:
        files = [entry for entry in source if entry.isfile() and entry.size < 128000
                 and entry.name.endswith('.go') and not entry.name.endswith('_test.go')][:80]
        for entry in files:
            text = source.extractfile(entry).read().decode(errors='replace')
            for name, declaration in re.findall(r'(?ms)^type\s+(\w+)\s+struct\s*\{(.*?)^\}', text):
                fields = {}
                for field, kind, tag in re.findall(r'(?m)^\s*([A-Z]\w*)\s+([*\[\]\w.]+)[ \t]*(?:`([^`\n]*)`)?', declaration):
                    mapped = re.search(r'\bjson:"([^",]*)', tag)
                    if mapped and mapped[1] == '-':
                        continue
                    fields[(mapped[1] if mapped and mapped[1] else field)] = kind
                if fields.keys() & keys:
                    structs.append((len(fields.keys() & keys), name, fields))
    best, name, fields = max(structs, default=(0, '', {}), key=lambda item: item[0])
    if best < 2:
        return []
    anchor = max(examples, key=lambda record: len(record.keys() & fields.keys()))
    variants = []
    for field, kind in fields.items():
        if kind == 'bool' or kind == '*' + name:
            value = True if kind == 'bool' else dict(anchor)
            if anchor.get(field) != value:
                variants.append({**anchor, field: value})
    return variants


def encode_json(records):
    return '\n'.join(json.dumps(record, ensure_ascii=False, separators=(',', ':')) for record in records) + '\n'


def field_paths(record, root=()):
    for name, value in record.items():
        path = (*root, name)
        yield path, value
        if isinstance(value, dict) and len(path) < 3:
            yield from field_paths(value, path)


def json_value_variants(value):
    if isinstance(value, bool):
        return [not value, None]
    if isinstance(value, (int, float)):
        return [0, -1, 1000, None]
    if isinstance(value, str):
        if RFC3339.fullmatch(value):
            return ['2000-01-01T00:00:00Z', '2099-12-31T23:59:59Z', 'invalid-date', None]
        return ['', 'Café 東京', 'a long field with punctuation /:;', None]
    if isinstance(value, dict):
        return [{}, None]
    if isinstance(value, list):
        return [[], None]
    return [None]


def json_field_case(record, path, replacement):
    parent = result = dict(record)
    for name in path[:-1]:
        parent[name] = dict(parent[name])
        parent = parent[name]
    if replacement is ...:
        parent.pop(path[-1])
    else:
        parent[path[-1]] = replacement
    return result


def timestamp_boundaries(records):
    """Compare equal and adjacent timestamps using otherwise identical records."""
    pairs = set()
    rows = []
    for record in records:
        dates = [(path, value) for path, value in field_paths(record)
                 if isinstance(value, str) and RFC3339.fullmatch(value)]
        for (first, value), (second, _) in combinations(dates, 2):
            key = first, second
            if key in pairs:
                continue
            try:
                instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
                nearby = [instant + timedelta(seconds=delta) for delta in (-1, 0, 1)]
            except (ValueError, OverflowError):
                continue
            pairs.add(key)
            a, b = '.'.join(first), '.'.join(second)
            rows.append({'name': f'Timestamp ordering for {a} and {b}'[:100], 'category': 'JSON timestamp ordering',
                         'steps': [{'argv': [], 'stdin': encode_json([json_field_case(record, second, stamp.isoformat())])}
                                   for stamp in nearby],
                         '_provenance': {'kind': 'generated', 'input_family': 'JSON timestamp ordering',
                                         'semantic_facet': f'JSON timestamp ordering {a} {b}'}})
            if len(rows) == 6:
                return rows
    return rows


def option_probes(options, turn):
    settings = []
    for index, (name, values) in enumerate(options.items()):
        if name in ('--help', '-help', '-h', '--version', '-version', '-V'):
            continue
        base = name.lstrip('-')
        if name.startswith('--') and '-' + base in options:
            continue
        if len(values) > 1:
            values = [value for value in values if value != ('invalid',)] or values
        settings.append((name, [name, *values[(turn + index) % len(values)]]))
    combos = [args for _, args in settings]
    combos += [[*a, *b] for (_, a), (_, b) in combinations(settings[:12], 2)]
    if combos:
        offset = turn * 5 % len(combos)
        return (combos[offset:] + combos[:offset])[:10]
    return []


def json_inputs(records, options, turn, typed=()):
    if not records:
        return []
    index = (turn * 3) % len(records)
    anchor = records[index]
    rich = max(records, key=lambda item: len(list(field_paths(item))))
    group = (records[index:] + records[:index])[:3]
    datasets = [('JSON record', encode_json([anchor])), ('JSON record stream', encode_json(group)),
                ('JSON mixed record stream', encode_json([rich, *group[:2]])),
                ('JSON malformed stream', encode_json([anchor]) + '{\n')]
    if turn == 0:
        datasets.extend(('JSON example', encode_json([item])) for item in records[:12])
        datasets += [('JSON empty object', '{}\n'), ('JSON empty array', '[]\n'), ('JSON null', 'null\n')]
    for record in typed:
        datasets.append(('JSON typed optional field', encode_json([record, anchor])))
    atoms = list(field_paths(rich))
    if atoms:
        start = (turn * 4) % len(atoms)
        for path, value in (atoms[start:] + atoms[:start])[:4]:
            choices = [..., *json_value_variants(value)]
            for replacement in choices[:2] if turn == 0 else choices[turn % len(choices):][:2]:
                mutation = json_field_case(rich, path, replacement)
                datasets.append(('JSON optional field' if replacement is ... else 'JSON field boundary', encode_json([mutation])))
    rows = [{'name': f'{family} {turn + 1}.{index + 1}', 'category': family + ' input', 'argv': [], 'stdin': data,
             '_provenance': {'kind': 'generated', 'input_family': family}}
            for index, (family, data) in enumerate(datasets)]
    flag_data = encode_json([rich, *(list(typed)[turn % len(typed):][:2] if typed else group[:2])])
    for argv in option_probes(options, turn):
        label = 'JSON options ' + ' '.join(arg for arg in argv if arg.startswith('-'))
        rows.append({'name': label[:100], 'category': label[:60],
                     'steps': [{'argv': [], 'stdin': flag_data}, {'argv': argv, 'stdin': flag_data}],
                     '_provenance': {'kind': 'generated', 'input_family': 'JSON option contrast', 'contrast': True}})
    return rows
