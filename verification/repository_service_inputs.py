"""Use closed local fixtures for network clients and file watchers."""
import hashlib
import re


LOOPBACK_HTTP = 'http://127.0.0.1:18088'


def local_case(name, family, argv, **fields):
    return {'name': name, 'category': family, 'argv': argv, **fields,
            '_provenance': {'kind': 'generated', 'input_family': family}}


def file_server_inputs(options, turn):
    if '-i' not in options or '-p' not in options:
        return []
    files = {'site/intro.txt': 'Local café\nSecond line\n',
             'site/index.html': '<!doctype html><p>Sample collection</p>\n',
             'site/sub/note.txt': 'In the nested directory\n', 'site/.note': 'Hidden local note\n'}
    bind = ['-i', '127.0.0.1', '-p', '18089']
    filesystem = {path: {'kind': 'directory'} for path in ('site', 'site/sub')}
    mtimes = dict.fromkeys(files.keys() | filesystem, 946684800)

    def scenario(name, family, paths, flags=()):
        requests = [{'method': method, 'path': path} for method, path in paths]
        return local_case(name, family, [*bind, *flags, 'site'], files=files, http_server=requests,
                          filesystem=filesystem, fixture_mtimes=mtimes)

    cases = [
        scenario('Read one local file and its headers', 'File server content',
                 [('GET', '/intro.txt'), ('HEAD', '/intro.txt')]),
        scenario('Compare directory paths with and without the trailing separator', 'File server directory',
                 [('GET', '/sub'), ('GET', '/sub/'), ('GET', '/sub/note.txt')]),
        scenario('Report a file absent from the served directory', 'File server missing path', [('GET', '/absent.txt')]),
        scenario('List the local directory with a different order', 'File server listing',
                 [('GET', '/?sort=name&order=' + ('asc', 'desc')[turn % 2]), ('GET', '/sub/')]),
        local_case('Read an inclusive byte range from a local file', 'File server range response',
                   [*bind, 'site'], files=files, http_server=[
                       {'method':'GET', 'path':'/intro.txt', 'range':'bytes=0-4', 'observe':['Content-Range']},
                       {'method':'HEAD', 'path':'/intro.txt', 'observe':['Accept-Ranges','Last-Modified']},
                   ]),
    ]
    if '--index' in options:
        cases.append(scenario('Use the local index document when visiting the root', 'File server index',
                              [('GET', '/'), ('GET', '/index.html')], ('--index', 'index.html')))
        if '--spa' in options:
            cases.append(scenario('Use the local index document for a client-side route', 'File server SPA index',
                                  [('GET', '/local-view')], ('--index', 'index.html', '--spa')))
    if '--title' in options:
        cases.append(scenario('Include the selected title in the directory document', 'File server title',
                              [('GET', '/')], ('--title', ('Notes', 'Samples', 'Fixture files')[turn % 3])))
    cases.append(scenario('Read raw file listings at two directory levels', 'File server raw listing',
                          [('GET', '/?raw=true'), ('GET', '/sub/?raw=true')]))
    for flag, arguments, category, paths in (
            ('--disable-indexing', (), 'File server listing disabled', ('/', '/sub/', '/intro.txt')),
            ('--pretty-urls', (), 'File server extensionless routes', ('/index', '/index/', '/intro.txt')),
            ('--show-wget-footer', (), 'File server download hints', ('/', '/sub/')),
            ('--file-external-url', (LOOPBACK_HTTP,), 'File server alternate file links', ('/', '/sub/')),
    ):
        if flag in options:
            cases.append(scenario(category, category, [('GET', path) for path in paths], (flag, *arguments)))
    if '--readme' in options:
        cases.append(local_case('Render a Markdown catalogue alongside a local file listing', 'File server README',
                                [*bind, '--readme', 'site'],
                                files={'site/README.md': '# Opening notes\n\n**Example** from a local file.\n',
                                       'site/intro.txt': files['site/intro.txt']},
                                http_server=[{'method': 'GET', 'path': '/'}, {'method': 'GET', 'path': '/?raw=true'}]))
    if '--auth' in options:
        credentials = 'fixture-reader:sample-access'
        for algorithm in ('plain', 'sha256', 'sha512'):
            configured = credentials
            if algorithm != 'plain':
                name, password = credentials.split(':')
                configured = f'{name}:{algorithm}:{hashlib.new(algorithm, password.encode()).hexdigest()}'
            cases.append(local_case(f'Request a local file with documented {algorithm} authentication',
                                    'File server configured access', [*bind, '--auth', configured, 'site'],
                                    files={'site/intro.txt': files['site/intro.txt']},
                                    http_server=[{'method': 'GET', 'path': '/intro.txt',
                                                  'observe': ['WWW-Authenticate']},
                                                 {'method': 'GET', 'path': '/intro.txt',
                                                  'basic_auth': credentials}]))
    if '--upload-files' in options:
        cases.append(local_case(
            'Upload a small local document and read it back', 'File server upload',
            [*bind, '--upload-files', '--', 'site'],
            files={'site/index.html':files['site/index.html'],'outbound/message.txt':'local upload fixture\n'},
            http_server=[{'method':'GET','path':'/message.txt'},
                         {'method':'POST','path':'/upload?path=/','upload':'outbound/message.txt'},
                         {'method':'GET','path':'/message.txt'}],
        ))
        for algorithm in ('sha256', 'sha512'):
            for matches in (True, False):
                upload = {'method': 'POST', 'path': '/upload?path=/',
                          'upload': 'outbound/message.txt',
                          'upload_hash': {'algorithm': algorithm, 'matches': matches}}
                condition = 'matching' if matches else 'mismatched'
                cases.append(local_case(f'Check a {condition} {algorithm.upper()} file upload',
                                        'File server upload checksum', [*bind, '--upload-files', '--', 'site'],
                                        files={'site/index.html': files['site/index.html'],
                                               'outbound/message.txt': 'local checksum fixture\n'},
                                        http_server=[upload, {'method': 'GET', 'path': '/message.txt'}]))
        if '--mkdir' in options:
            cases.append(local_case('Make a new directory and verify it can be listed', 'File server directory form',
                                    [*bind, '--upload-files', '--mkdir', 'site'], files=files,
                                    http_server=[{'method': 'HEAD', 'path': '/dataset/'},
                                                 {'method': 'POST', 'path': '/upload?path=/', 'mkdir': 'dataset'},
                                                 {'method': 'GET', 'path': '/dataset/?raw=true'}]))
    if '--enable-webdav' in options:
        for target in ('/intro.txt', '/sub/'):
            cases.append(local_case('Inspect private WebDAV properties for ' + target,
                                    'File server WebDAV metadata', [*bind, '--enable-webdav', 'site'], files=files,
                                    filesystem=filesystem, fixture_mtimes=mtimes,
                                    http_server=[{'method': 'OPTIONS', 'path': target},
                                                 {'method': 'PROPFIND', 'path': target, 'depth': '0'},
                                                 {'method': 'PROPFIND', 'path': target, 'depth': '1'}]))
    for kind, flag in (('tar', '--enable-tar'), ('tar_gz', '--enable-tar-gz'), ('zip', '--enable-zip')):
        if flag not in options:
            continue
        query = '?download=' + kind
        cases.append(local_case('Read nested file contents in the ' + kind + ' download',
                                'File server archive ' + kind, [*bind, flag, 'site'], files=files,
                                http_server=[{'method': 'GET', 'path': '/' + query, 'archive': kind,
                                              'observe': ['Content-Disposition']},
                                             {'method': 'GET', 'path': '/sub/' + query, 'archive': kind,
                                              'observe': ['Content-Disposition']}]))
    return cases


def website_inputs(options, turn):
    route = '/links.html'
    groups = (('/sample', '/nested'), ('/sample', '/absent'), ('/redirect', '/absent'),
              ('/links.html#details', '/links.html#unlisted'), ('./sample', './absent'),
              ('/sample?topic=tea', '/absent'), ('/sample', '/sample', '/absent'))
    variants = [[], *[[flag] for flag in ('--json', '--ignore-fragments', '--verbose', '--one-page-only')
                      if options.get(flag) == [()]]]
    configurations = (('--exclude', '/absent'), ('--include', '/absent|/links.html'),
                      ('--accepted-status-codes', '200,404'), ('--max-redirections', '0'),
                      ('--max-response-body-size', '45'), ('--max-connections', '1'),
                      ('--max-connections-per-host', '1'), ('--format', 'junit'), ('--color', 'never'))
    settings = [(flag, value) for flag,value in configurations if flag in options]

    def load(rule, links, topic, label, *, head='', extra=''):
        body = '<!doctype html><html><head>' + head + '</head><body><h1 id="details">Sample links</h1>'
        body += ''.join(f'<a href="{path}">Record {i + 1}</a> ' for i, path in enumerate(links))
        return local_case(label, topic, [*rule, LOOPBACK_HTTP + route],
                          files={'links.html':body + extra + '</body></html>'},
                          loopback_http={'fixture':'links.html', 'path':route})

    rows = [load(variants[(turn + i) % len(variants)], links, 'Website link status and reference',
                 'Inspect private website link layout ' + str(i + 1)) for i,links in enumerate(groups)]
    if settings:
        offset = turn * 3 % len(settings)
        for flag,value in (settings[offset:] + settings[:offset])[:5]:
            rows.append(load([flag,value], ('/redirect','/sample','/absent'), 'Website checking option ' + flag,
                             'Use a documented option on private links'))
    for flag, label in [('--follow-robots-txt','Apply the local robot rules'),
                         ('--follow-sitemap-xml','Read the local sitemap')]:
        if flag in options:
            rows.append(load([flag], ('/sample','/absent'), 'Website indexing metadata', label))
    additions = [
        load([], ('/absent',), 'Website alternate image sources',
             'Read responsive image URLs and an inline data resource',
             extra='<picture><source srcset="/sample 1x, /absent 2x">'
                   '<img src="data:text/plain;base64, VGVzdA=="></picture>'),
        load([], ('/left.html','/right.html','/absent'), 'Website shared link cache',
             'Check one resource linked from two local pages'),
        load([], ('/sample','/absent'), 'Website link sources',
             'Follow image alternatives and social metadata on the local website',
             head='<link rel="dns-prefetch" href="//127.0.0.1:18088">'
                  '<meta property="og:image" content="/sample">',
             extra='<img srcset="/sample 1x, /absent 2x" src="/sample">'),
        load([], ('sample','absent',''), 'Website base URL', 'Resolve relative links using the document base',
             head='<base href="/">'),
        load([], ('/sample',' /absent ','mailto:fixture@example.invalid','http://['),
             'Website link syntax', 'Report invalid links and skip a non-HTTP resource reference'),
        load([], ('/sample',), 'Website base URL', 'Report invalid document base metadata',
             head='<base href="http://[">'),
        local_case('Report that the private starting URL returns text instead of a page', 'Website response type',
                   [LOOPBACK_HTTP + '/plain'], loopback_http=True),
    ]
    for flag, value, label in (
            ('--header','User-Agent: LocalFixture','Send an explicit client identifier to the local server'),
            ('--header','User-Agent','Report a header missing its colon separator'),
            ('--include','[','Report an unsupported include pattern'),
            ('--exclude','[','Report an unsupported exclude pattern'),
            ('--accepted-status-codes','200..404','Evaluate a documented interval of response status codes'),
            ('--accepted-status-codes','404','Evaluate a single documented response status'),
            ('--accepted-status-codes','none','Report an invalid status-code value'),
            ('--rate-limit','10','Use a bounded local request rate')):
        if flag in options:
            additions.append(load([flag,value], ('/sample','/absent'), 'Website option ' + flag, label))
    if {'--experimental-verbose-json','--json'} <= options.keys():
        additions.append(load(['--json','--experimental-verbose-json'], ('/sample',),
                              'Website status JSON', 'Include successful resources in the local JSON report'))
    if '--junit' in options:
        additions.append(load(['--junit'], ('/absent',), 'Website JUnit output', 'Use the documented JUnit switch'))
    if {'--header','--verbose'} <= options.keys():
        additions.append(load(['--header','Accept: application/json','--verbose'], ('/accept-check',),
                              'Website content negotiation', 'Read a local response that requires an explicit Accept header'))
    for flag in ('--proxy','--dns-resolver'):
        if flag in options:
            additions.append(load([flag,'127.0.0.1:18087'], ('/absent',), 'Website local transport options',
                                  'Observe a documented transport option with a vacant loopback port'))
    if {'--format','--verbose'} <= options.keys():
        additions.append(load(['--format','junit','--verbose'], ('/absent',),
                              'Website output option conflicts', 'Report incompatible JUnit verbosity settings'))
    return additions + rows


def service_inputs(docs, help_text, options, turn):
    description = '\n'.join([*docs.values(), help_text])
    if re.search(r'\bserve files and dirs over HTTP\b', description, re.I):
        return file_server_inputs(options, turn)
    if re.search(r'\bwebsite link checker\b', description, re.I):
        return website_inputs(options, turn)
    if re.search(r'\b(?:curl|HTTPie)\b', description) and re.search(r'\bHTTP\b', description):
        rows = [
            local_case('Read a local HTTP response', 'HTTP response', [LOOPBACK_HTTP + '/sample'], loopback_http=True),
            local_case('Handle a local missing route', 'HTTP status handling', [LOOPBACK_HTTP + '/absent'],
                       loopback_http=True),
            local_case('Follow a local redirect', 'HTTP redirect', ['GET', LOOPBACK_HTTP + '/redirect'],
                       loopback_http=True),
            local_case('Read only local HTTP metadata', 'HTTP method HEAD', ['HEAD', LOOPBACK_HTTP + '/sample'],
                       loopback_http=True),
            local_case('Send a record to a local API', 'HTTP method POST',
                       ['POST', LOOPBACK_HTTP + '/echo', 'label=example', 'X-Sample:fixture'], loopback_http=True),
            local_case('Append an escaped query and a typed JSON field', 'HTTP request data',
                       ['POST', LOOPBACK_HTTP + '/echo?kind=sample', f'q==entry {turn % 4}',
                        'quantity:=5', 'label=two words', 'Accept:application/json'], loopback_http=True),
            local_case('Send explicit JSON through standard input', 'HTTP piped JSON',
                       ['POST', LOOPBACK_HTTP + '/echo', '-H', 'Content-Type: application/json'],
                       stdin='{"sample":[1,2],"label":"local"}\n', loopback_http=True),
            local_case('Use a local URL without an explicit scheme', 'HTTP URL shorthand',
                       [(['//127.0.0.1:18088/sample', '127.0.0.1:18088/sample', ':18088/sample'][turn % 3])],
                       loopback_http=True),
            local_case('Show local response metadata to a terminal', 'HTTP terminal output',
                       ['HEAD', LOOPBACK_HTTP + '/sample'], loopback_http=True, terminal_graphics='iterm2'),
            local_case('Show local JSON to a terminal', 'HTTP terminal JSON',
                       ['GET', LOOPBACK_HTTP + '/sample'], loopback_http=True, terminal_graphics='iterm2'),
        ]
        if 'version' in description and turn == 0:
            rows.append(local_case('Read the application version command', 'HTTP client version', ['version']))
        if '--curl' in description:
            rows.append(local_case('Preview an HTTP command with quoted fields', 'HTTP command preview',
                                   ['--curl', 'POST', ':18088/echo?format=compact', 'label=two words',
                                    'size:=2', 'q==spaces and more', 'Content-Type: application/json'],
                                   loopback_http=True))
        if '--pretty' in description:
            rows.append(local_case('Format the local HTTP headers and JSON', 'HTTP formatted response',
                                   ['--pretty', LOOPBACK_HTTP + '/sample'], loopback_http=True))
        if '--form' in description or '-F' in options:
            rows.append(local_case('Send a form field to a local API', 'HTTP local form',
                                   ['POST', LOOPBACK_HTTP + '/echo', '-F', f'label=fixture-{turn % 3}'],
                                   loopback_http=True))
        if '-print' in options and '-pretty' in options:
            output = ('A', 'H', 'B', 'h', 'b', 'HBhb')[turn % 6]
            rows.append(local_case('Choose which HTTP request and response parts to print', 'HTTP print selection',
                                   ['-print=' + output, '-pretty=true', 'GET', LOOPBACK_HTTP + '/nested'],
                                   loopback_http=True, terminal_graphics='iterm2'))
            rows.append(local_case('Format nested JSON through a terminal', 'HTTP terminal formatting',
                                   ['-print=HBhb', 'POST', LOOPBACK_HTTP + '/echo', 'sample=value'],
                                   loopback_http=True, terminal_graphics='iterm2'))
            rows[0:0] = [
                local_case('Display the selected response header in a terminal', 'HTTP response header selection',
                           ['-print=h', 'HEAD', LOOPBACK_HTTP + '/minimal-headers'],
                           loopback_http=True, terminal_graphics='iterm2'),
                local_case('Show the request body selected for terminal output', 'HTTP request body selection',
                           ['-print=B', 'POST', LOOPBACK_HTTP + '/echo', 'label=local sample'],
                           loopback_http=True, terminal_graphics='iterm2'),
                local_case('Render an escaped quotation mark inside a JSON field', 'HTTP JSON string escaping',
                           ['-print=b', 'GET', LOOPBACK_HTTP + '/quoted'],
                           loopback_http=True, terminal_graphics='iterm2'),
                local_case('Infer POST from a field after the URL', 'HTTP method inference',
                           ['-print=b', LOOPBACK_HTTP + '/echo', 'label=local sample'], loopback_http=True),
                local_case('Report that an explicit method needs a URL', 'HTTP missing URL',
                           ['GET'], stderr_normalizer='go_log_timestamp'),
                local_case('Report that a request field names a directory', 'HTTP local input errors',
                           ['-print=b', 'POST', LOOPBACK_HTTP + '/echo', 'note=@notes'],
                           files={'notes/record.txt': 'local note\n'}, loopback_http=True,
                           stderr_normalizer='go_log_timestamp'),
            ]
            if '-body' in options:
                rows.append(local_case('Send an explicit local request body', 'HTTP raw body',
                                       ['-body=raw sample', 'PUT', LOOPBACK_HTTP + '/echo'], loopback_http=True))
            for data in ('{"rows":[{"value":2}]}\n', 'plain fixture\n'):
                rows.append(local_case('Read a redirected request body from a regular file', 'HTTP file standard input', [],
                                       steps=[{'argv':['POST', LOOPBACK_HTTP + '/echo'], 'stdin':data, 'stdin_mode':'file'}],
                                       loopback_http=True))
            if '-form' in options:
                rows.append(local_case('Submit a local form using documented short flags', 'HTTP form formatting',
                                       ['-form=true', 'POST', LOOPBACK_HTTP + '/echo', 'label=two words'],
                                       loopback_http=True))
            if '-json' in options:
                for suffix in ('', '?category=sample'):
                    rows.append(local_case('Add a query parameter to the local URL', 'HTTP query parameters',
                                           ['-json=false', '-print=b', 'GET', LOOPBACK_HTTP + '/inspect' + suffix,
                                            'name=local item', 'Host:sample.invalid'],
                                           loopback_http=True))
                rows.append(local_case('Read request data from a local file', 'HTTP field file',
                                       ['-print=b', 'POST', LOOPBACK_HTTP + '/echo', 'note=@message.txt'],
                                       files={'message.txt': 'from a local file'}, loopback_http=True))
                rows.append(local_case('Report an absent request data file', 'HTTP field file errors',
                                       ['-print=b', 'POST', LOOPBACK_HTTP + '/echo', 'note=@missing.txt'],
                                       loopback_http=True))
                if '-form' in options:
                    rows.append(local_case('Upload a synthetic note as a multipart form', 'HTTP form file',
                                           ['-json=false', '-form=true', '-print=b', 'POST', LOOPBACK_HTTP + '/echo',
                                            'note@message.txt', 'group=local'],
                                           files={'message.txt': 'from a local form'}, loopback_http=True))
                    rows.append(local_case('Report a file upload outside form mode', 'HTTP form validation',
                                           ['-json=false', '-print=b', 'POST', LOOPBACK_HTTP + '/echo',
                                            'note@message.txt'], files={'message.txt': 'sample'}, loopback_http=True))
                    rows[0:0] = [
                        local_case('Infer POST from a named local file', 'HTTP form method inference',
                                   ['-json=false', '-form=true', '-print=b', LOOPBACK_HTTP + '/echo',
                                    'note@message.txt'], files={'message.txt': 'form sample\n'}, loopback_http=True),
                        local_case('Report the missing part of a local form upload', 'HTTP missing form file',
                                   ['-json=false', '-form=true', '-print=b', 'POST', LOOPBACK_HTTP + '/echo',
                                    'note@missing.txt'], loopback_http=True,
                                   stderr_normalizer='go_log_timestamp'),
                    ]
            if '-auth' in options:
                rows.append(local_case('Send a synthetic username to the private HTTP fixture', 'HTTP authentication format',
                                       ['-auth=fixture:example', '-print=b', LOOPBACK_HTTP + '/inspect'],
                                       loopback_http=True))
            if '-proxy' in options:
                rows.append(local_case('Explain an invalid proxy address', 'HTTP proxy option validation',
                                       ['-proxy=http://[invalid', '-print=b', LOOPBACK_HTTP + '/sample']))
            for path in ('/plain', '/compressed'):
                rows.append(local_case('Read a local response with a declared representation', 'HTTP response encoding',
                                       ['-print=b', 'GET', LOOPBACK_HTTP + path], loopback_http=True,
                                       terminal_graphics='iterm2'))
            if '-download' in description:
                for path, target in [('/attachment', 'sample.bin'), ('/unnamed.bin', 'unnamed.bin'),
                                     ('/stream.bin', 'stream.bin')]:
                    rows.append(local_case('Save a local response to a file', 'HTTP file download', [],
                                           steps=[{'argv':['-download=true', LOOPBACK_HTTP + path]}], watch={target:'content'},
                                           stdout_normalizer='http_download', loopback_http=True))
                rows.insert(0, local_case('Save a size-declared response delivered in small chunks',
                                          'HTTP chunk-paced download', [],
                                          steps=[{'argv':['-download=true', LOOPBACK_HTTP + '/sample-paced.bin']}],
                                          watch={'sample-paced.bin':'content'}, loopback_http=True,
                                          stdout_normalizer='http_download', environment={'GOMAXPROCS': '1'}))
                rows.insert(0, local_case('Report that the local download destination is a directory',
                                          'HTTP download destination error',
                                          ['-download=true', LOOPBACK_HTTP + '/attachment'],
                                          files={'sample.bin/existing.txt': 'local placeholder\n'},
                                          loopback_http=True, stderr_normalizer='go_log_timestamp'))
            if '-b.N' in description and '-b.C' in description:
                route = ('/sample', '/absent', '/nested')[turn % 3]
                rows.insert(0, local_case('Measure four local requests with one worker', 'HTTP bounded request report',
                                          ['-bench=true', '-b.N=4', '-b.C=1', LOOPBACK_HTTP + route],
                                          stdout_normalizer='http_benchmark', loopback_http=True,
                                          environment={'GOMAXPROCS': '1'}))
        for flag in ('--headers', '--body', '--verbose', '--json', '--follow', '--get', '--compressed', '-I'):
            if options.get(flag) == [()]:
                rows.append(local_case('Change local HTTP output with ' + flag, 'HTTP option ' + flag,
                                       [flag, LOOPBACK_HTTP + ('/redirect' if flag == '--follow' else '/sample')],
                                       loopback_http=True))
        return rows
    if re.search(r'\b(?:ICMP|ping)\b', description, re.I) and ('-c' in options or '--count' in options):
        flag = '--count' if '--count' in options else '-c'
        count = str(turn % 3 + 1)
        rows = [local_case(f'Check {host} over private loopback', family,
                           [flag, count, host], stdout_normalizer='icmp_timing')
                for host, family in [('127.0.0.1', 'Loopback IPv4'), ('::1', 'Loopback IPv6')]]
        privileged = next((name for name in ('--privilege', '-P') if options.get(name) == [()]), None)
        if privileged:
            rows.append(local_case('Report the local privileged socket result', 'Loopback socket mode',
                                   [flag, '1', privileged, '127.0.0.1'], stdout_normalizer='icmp_timing'))
        rows.append(local_case('Interrupt a bounded local echo sequence', 'Loopback interrupt', [],
                               steps=[{'argv': [flag, '3', '127.0.0.1'], 'interrupt_ms': 750}],
                               stdout_normalizer='icmp_timing'))
        default = re.search(r'(?im)^.*--count[^\n]*default:\s*(\d+)\b', help_text)
        if turn == 0 and default and 6 <= (limit := int(default[1])) <= 21:
            rows.append(local_case('Observe replies just beyond the documented default count', 'Loopback count boundary', [],
                                   steps=[{'argv': [flag, str(limit + 1), '127.0.0.1'],
                                           'timeout_seconds': limit + 7}],
                                   stdout_normalizer='icmp_timing'))
        return rows
    if re.search(r'\b(?:kqueue|inotify)\b', description, re.I) and re.search(r'\bfiles?\s+change', description):
        name = 'watch.txt'
        data = {'files': {name: 'Initial content\n'}, 'stdin': name + '\n',
                'file_event': {'path': name, 'replacement': f'Updated sample {turn % 3 + 1}\n'}}
        command = ['-n', '/bin/cat', name] if options.get('-n') == [()] else ['/bin/cat', name]
        rows = [local_case('Repeat an action when a local file changes', 'File change event', command, **data)]
        if re.search(r'\buse -h\b', help_text):
            rows.append(local_case('Read a summary of the watcher options', 'File watcher help', ['-h']))
        for flag in ('-a', '-c', '-p', '-r'):
            if options.get(flag) == [()]:
                rows.append(local_case('Observe a file event with ' + flag, 'File event ' + flag,
                                       [flag, *command], **data))
        if options.get('-z') == [()] and options.get('-p') == [()] and options.get('-n') == [()]:
            rows.append(local_case('Run once in response to a file change', 'File one-shot event',
                                   ['-n', '-p', '-z', '/bin/cat', name], **data))
            rows.append(local_case('Use the pathname reported by the watcher', 'File event path substitution',
                                   ['-n', '-p', '-z', '/bin/cat', '/_'], **data))
        if '-z' in options and '-n' in options:
            entries = ('watch.txt\n', 'watch.txt\nwatch.txt\n', './watch.txt\nmissing.txt\n')
            rows.extend([
                local_case('Run a local command once on a declared file', 'One-shot file watcher',
                           ['-n', '-z', '/bin/cat', 'watch.txt'], files=data['files'], stdin=entries[turn % len(entries)]),
                local_case('Forward a child utility failure to the caller', 'File watcher child exit',
                           ['-n', '-z', '/bin/false'], files=data['files'], stdin='watch.txt\n'),
                local_case('Report a watch list with no existing file', 'File watcher input errors',
                           ['-n', '-z', '/bin/true'], stdin='missing.txt\n'),
            ])
            if '-s' in options:
                rows.append(local_case('Run a documented shell-mode command locally', 'File watcher shell mode',
                                       ['-n', '-z', '-s', 'printf "local watch\\n"'], files=data['files'],
                                       stdin='watch.txt\n'))
                rows.append(local_case('Forward the signal status of a local utility', 'File watcher signal status',
                                       ['-n', '-z', '-s', 'kill -TERM $$'], files=data['files'], stdin='watch.txt\n'))
            rows.append(local_case('Explain why a controlling terminal is required', 'File watcher terminal error',
                                   ['-z', '/bin/true'], files=data['files'], stdin='watch.txt\n'))
            if '-c' in options:
                for clear in (['-c'], ['-c', '-c']):
                    rows.append(local_case('Clear the display before the one-shot utility', 'File watcher screen clearing',
                                           ['-n', '-z', *clear, '/bin/cat', name], files=data['files'],
                                           stdin='watch.txt\n'))
        if {'-d', '-p', '-n'} <= options.keys():
            for operation, path in [('create', 'docs/new.txt'), ('remove', 'docs/watched.txt')]:
                rows.append(local_case('Observe directory activity after file ' + operation,
                                       'File watcher directory ' + operation,
                                       ['-n', '-p', '-d', '/bin/true'],
                                       files={'docs/watched.txt': 'existing sample\n'}, stdin='docs/watched.txt\n',
                                       file_event={'path': path, 'operation': operation}))
        if {'-n', '-z', '-x'} <= options.keys():
            awk = 'BEGIN { print "local status filter" } { print "event fields", NF }\n'
            rows.append(local_case('Read local file events through a configured status filter',
                                   'File watcher status output', ['-n', '-z', '-x', '-x', '/bin/true'],
                                   files={**data['files'], 'status.awk': awk}, stdin='watch.txt\n',
                                   environment={'ENTR_STATUS_SCRIPT': 'status.awk'}))
            rows.append(local_case('Close the status filter after observing a local change',
                                   'File watcher status cleanup', ['-n', '-p', '-x', '-x', '/bin/cat', name],
                                   **{**data, 'files': {**data['files'], 'status.awk': awk}},
                                   environment={'ENTR_STATUS_SCRIPT': 'status.awk'}))
            rows.insert(0, local_case('Handle a local status filter that exits during a watched command',
                                      'File watcher closed status stream',
                                      ['-n', '-x', '-x', '/bin/sleep', '0.7'],
                                      files={**data['files'], 'status.awk': 'BEGIN { system("sleep 0.25"); exit 0 }\n'},
                                      stdin='watch.txt\n', environment={'ENTR_STATUS_SCRIPT': 'status.awk'}))
            rows.append(local_case('Install the default status filter at a local output path',
                                   'File watcher generated status filter', [], files=data['files'],
                                   steps=[{'argv': ['-n', '-z', '-x', '-x', '/bin/true'], 'stdin': 'watch.txt\n'}],
                                   environment={'ENTR_STATUS_SCRIPT': 'filters/status.awk'},
                                   watch={'filters/status.awk': 'content'}))
            rows.append(local_case('Observe a local status filter stopped by a signal', 'File watcher filter signal',
                                   ['-n', '-x', '-x', '/bin/true'],
                                   files={**data['files'], 'status.awk': 'BEGIN { system("kill -TERM $PPID") }\n'},
                                   stdin='watch.txt\n', environment={'ENTR_STATUS_SCRIPT': 'status.awk'}))
            if '-s' in options:
                rows.insert(0, local_case('Observe a one-shot utility terminated by its own signal',
                                          'File watcher utility signal output',
                                          ['-n', '-z', '-x', '-x', '-s', 'kill -TERM "$$"'],
                                          files={**data['files'], 'status.awk': '{ next }\n'}, stdin='watch.txt\n',
                                          environment={'ENTR_STATUS_SCRIPT': 'status.awk'}))
        if '-r' in options:
            for configured in ('HUP', 'SIGHUP', 'SIGUNKNOWN'):
                if configured == 'SIGUNKNOWN':
                    rows.append(local_case('Reject an unsupported restart signal name',
                                           'File watcher restart validation', ['-n', '-r', '/bin/true'],
                                           files=data['files'], stdin='watch.txt\n',
                                           environment={'ENTR_RESTART_SIGNAL': configured}))
                else:
                    rows.append(local_case('Apply a documented restart signal to the local child',
                                           'File watcher restart configuration', ['-n', '-r', '/bin/cat', name],
                                           **data, environment={'ENTR_RESTART_SIGNAL': configured}))
        rows.append(local_case('Read watched paths and switch to a controlling terminal', 'File watcher terminal',
                               ['/bin/echo', 'Watching local fixture'],
                               files={**data['files'], 'paths.txt': 'watch.txt\n'},
                               terminal={'stdin_file': 'paths.txt', 'actions': [' '], 'quit': 'q', 'settle_ms': 350}))
        if {'-n', '-p', '-z'} <= options.keys():
            rows.extend([
                local_case('Observe an atomic replacement of a watched file', 'File watcher replaced files',
                           ['-n', '-p', '-z', '/bin/cat', name], files=data['files'], stdin='watch.txt\n',
                           file_event={'path': name, 'operation': 'replace', 'replacement': 'New file contents\n'}),
                local_case('Re-run after a local file permission change', 'File watcher permission changes',
                           ['-n', '-p', '-z', '/bin/cat', name], files=data['files'], stdin='watch.txt\n',
                           file_event={'path': name, 'operation': 'chmod'}),
                local_case('Report a local utility name that cannot be found', 'File watcher utility errors',
                           ['-n', '-z', 'missing-local-utility'], files=data['files'], stdin='watch.txt\n'),
            ])
        if {'-d', '-n', '-z'} <= options.keys():
            rows.append(local_case('Watch two files from the same directory', 'File watcher shared directories',
                                   ['-n', '-z', '-d', '/bin/echo', 'two local files'],
                                   files={'docs/one.txt': 'one\n', 'docs/two.txt': 'two\n'},
                                   stdin='docs/one.txt\ndocs/two.txt\n'))
            rows.append(local_case('Report when a watched directory cannot be listed', 'File watcher directory errors',
                                   ['-n', '-z', '-d', '/bin/true'], files={'docs/one.txt': 'local\n'},
                                   filesystem={'docs': {'kind': 'directory', 'readable': False}},
                                   stdin='docs/one.txt\n'))
        if '-z' in options:
            rows[0:0] = [
                local_case('Restore the terminal after a key starts a one-shot command',
                           'File watcher terminal restoration', ['-p', '-z', '/bin/echo', 'local utility finished'],
                           files={**data['files'], 'paths.txt': 'watch.txt\n'}, environment={'EV_TRACE': '1'},
                           terminal={'stdin_file': 'paths.txt', 'actions': [' '], 'quit': 'q', 'settle_ms': 350}),
                local_case('Watch a path supplied through a local symbolic link', 'File watcher link registration',
                           ['-n', '-z', '/bin/cat', 'alias.txt'], files=data['files'], stdin='alias.txt\n',
                           filesystem={'alias.txt': {'kind': 'symlink', 'target': name}}),
                local_case('React when a different file disappears from the watched directory',
                           'File watcher sibling removal', ['-n', '-p', '-d', '-z', '/bin/echo', 'local entry changed'],
                           files={'docs/keep.txt': 'registered\n', 'docs/remove.txt': 'temporary\n'},
                           stdin='docs/keep.txt\n', file_event={'path':'docs/remove.txt', 'operation':'remove'}),
            ]
            rows.append(local_case('Report startup diagnostics for a one-shot command', 'File watcher startup diagnostics',
                                   ['-n', '-z', '/bin/true'], files=data['files'],
                                   stdin='watch.txt\n', environment={'EV_TRACE': '1'}))
        return rows
    return []
