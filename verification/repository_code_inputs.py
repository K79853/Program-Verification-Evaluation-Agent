"""Deterministic small source trees for CLIs that inspect source code."""
import base64
import json
import re


GO_BODIES = (
    '''    total := n
    for i := 0; i < 4; i++ {
        if i % 2 == 0 {
            total += i
        } else {
            total -= i
        }
    }
    return total''',
    '''    values := []int{n, 2, 3}
    result := map[string]int{}
    for i, value := range values {
        switch i {
        case 0:
            result["first"] = value
        default:
            result["other"] += value
        }
    }
    return result["first"] + result["other"]''',
    '''    type number struct { value int }
    read := func(v *number) int { return v.value }
    item := &number{value: n}
    var value interface{} = item
    switch v := value.(type) {
    case *number:
        return read(v)
    default:
        return 0
    }''',
    '''    queue := make(chan int, 1)
    defer close(queue)
    select {
    case queue <- n:
    default:
    }
    select {
    case value := <-queue:
        return value
    default:
        return -1
    }''',
    '''    outer:
    for n > 0 {
        values := [...]int{1, 2, 3}
        for i := range values[:] {
            n -= i
            if n < 3 {
                break outer
            }
        }
    }
    return n''',
    '''    func() { n++ }()
    args := []int{(n + 2), 0, 4, 8}
    part := args[1:3:4]
    if length := len(part); length > 0 {
        return part[0]
    }
    return 0''',
    '''    done := func(values ...int) int {
        return values[0]
    }
    args := []int{n, 7}
    go done(args...)
    defer done(args...)
    box := interface{}(n)
    return done(box.(int))''',
    '''    value := struct{ item int }{item: n}
    func() { value.item++ }()
    const first = 0
    switch value.item {
    case first:
        fallthrough
    default:
        return (value.item)
    }''',
)


def proposal(label, family, argv, files, stdin=''):
    return {'name': label, 'category': family, 'argv': argv, 'stdin': stdin, 'files': files,
            '_provenance': {'kind': 'generated', 'input_family': family}}


def clone_inputs(options, turn):
    body = GO_BODIES[turn % len(GO_BODIES)]
    code = ('package sample\n\nimport _ "fmt"\n\ntype counter int\n'
            'func (c counter) %s(n int) int {\n' + body.replace('%', '%%') + '\n}\n')
    pair = {'first.go': code % 'First', 'nested/second.go': code % 'Second'}
    thresholds = [flag for flag in ('-threshold', '--threshold', '-t') if flag in options and options[flag] != [()]]
    args = [thresholds[0], ('8', '15', '24', '40')[turn % 4]] if thresholds else []
    rows = [proposal('Read a directory containing related functions', 'Go syntax directories', args + ['.'], pair),
            proposal('Compare two explicit Go files', 'Go syntax file operands', args + list(pair), pair)]
    for switches, family in [(('-files', '--files'), 'Go source file list'),
                             (('-html', '--html'), 'Go source HTML output'),
                             (('-plumbing', '--plumbing'), 'Go source machine output')]:
        flag = next((f for f in switches if options.get(f) == [()]), None)
        if flag:
            rows.append(proposal(family, family, [*args, flag], pair,
                                 '\n'.join('./' + path for path in pair) + '\n' if 'files' in flag else ''))
            if 'html' in flag and thresholds:
                indented = ('package sample\n\n\tfunc check(n int) {\n\t\t'
                            'déjà := n; if déjà > 0 { println(déjà) }\n\t\t'
                            'second := n; if second > 0 { println(second) }\n\t}\n')
                if turn % 2:
                    indented = code % 'Aligned'
                    indented = '\n'.join('\t' + line if not line.startswith(('package', 'import')) else line
                                         for line in indented.splitlines()) + '\n'
                    indented += (code % 'Alternative').split('type counter int\n', 1)[1]
                rows.append(proposal('Render duplicated code with indentation and adjacent statements', 'Go HTML indentation',
                                     [thresholds[0], '8' if turn % 2 else '4', flag, 'inline.go'],
                                     {'inline.go': indented}))
    if thresholds:
        repeated = 'package sample\nfunc tally(){\n' + '\n'.join(
            ('println(1)', 'println(2)', 'println(3)') * (2 + turn % 4)) + '\n}\n'
        offset = (turn % 2) * 2
        for boundary in (3, 9, 21, 120)[offset:offset + 2]:
            rows.append(proposal('Analyze repeated expressions at threshold ' + str(boundary), 'Go clone boundaries',
                                 [thresholds[0], str(boundary), 'repeated.go'], {'repeated.go': repeated}))
    vendor = next((f for f in ('-vendor', '--vendor') if options.get(f) == [()]), None)
    if vendor:
        changed = {'first.go': pair['first.go'], 'vendor/second.go': pair['nested/second.go']}
        rows.append({'name': 'Include a related file hidden in a vendor directory', 'category': 'Go vendor traversal',
                     'steps': [{'argv': args}, {'argv': [*args, vendor]}], 'files': changed,
                     '_provenance': {'kind': 'generated', 'input_family': 'Go vendor traversal', 'contrast': True}})
    if turn % 3 == 0:
        rows.append(proposal('Report a malformed Go file beside valid Go code', 'Go parser errors',
                             args + ['.'], {**pair, 'bad.go': 'package sample\nfunc incomplete(\n'}))
    if turn % 3 != 2:
        declarations = '''package sample
func %s(values ...int) int {
    ;
    args := append(values[:1], values[1:3:4]...)
    anyValue := interface{}(args[0])
    go func() { println(len(args)) }()
    if elem := args[0]; elem > 0 {
        switch total := len(args); cast := anyValue.(type) {
        case int:
            return cast + total + anyValue.(int)
        }
    }
    return 0
}
'''
        broad = {'types.go': declarations % 'First', 'nested/secondary.go': declarations % 'Second'}
        rows.append(proposal('Compare variadic functions and control-flow initializers', 'Go typed control flow',
                             [*args, *broad], broad))
    if thresholds and turn % 4 < 2:
        shared = ('    if n > 2 { n += 1 } else { n -= 1 }\n'
                  '    for i := 0; i < 3; i++ { n += i }\n'
                  '    switch n { case 4: n = 9; default: n = 8 }\n')
        first = 'package sample\nfunc %s(n int) int {\n\tprintln(n)\n' + shared + '\treturn n\n}\n'
        second = 'package sample\nfunc %s(n int) int {\n\tn *= 2\n' + shared + '\treturn n - 1\n}\n'
        forest = {'first.go': first % 'First', 'second.go': second % 'Second',
                  'nested/three.go': first % 'Third', 'nested/four.go': second % 'Fourth'}
        rows.append(proposal('Find common statements across partially matching files', 'Go partial statement clones',
                             [thresholds[0], ('4' if turn % 2 else '9'), *forest], forest))
    if verbose := next((f for f in ('-verbose', '--verbose', '-v') if options.get(f) == [()]), None):
        rows.append(proposal('Report scan progress for a valid Go package', 'Go progress diagnostics',
                             [*args, verbose, '.'], pair))
    html = next((f for f in ('-html', '--html') if options.get(f) == [()]), None)
    plumbing = next((f for f in ('-plumbing', '--plumbing') if options.get(f) == [()]), None)
    if html and plumbing:
        rows.append(proposal('Reject conflicting output modes', 'Go conflicting output modes', [html, plumbing], pair))
    if html:
        rows.append({'name': 'Report a full destination when writing a report', 'category': 'Full output destination',
                     'steps': [{'argv': [*args, html, *pair], 'stdout': 'full_device'}], 'files': pair,
                     '_provenance': {'kind': 'generated', 'input_family': 'unavailable output'}})
    rows.append(proposal('Scan an absent source path', 'Go missing path', ['absent.go'], {}))
    return rows


def error_inputs(options, turn):
    styles = (
        'returnsError()',
        '_ = returnsError()',
        'if err := returnsError(); err != nil { return }',
        '_, _ = returnsPair()',
        'anyValue := interface{}(7)\n_ = anyValue.(int)',
        'defer returnsError()\ngo returnsError()',
        'var audit func() error = returnsError\naudit()',
    )
    lines = styles[turn % len(styles)]
    program = ('package sample\nfunc returnsError() error { return nil }\n'
               'func returnsPair() (int, error) { return 0, nil }\n'
               f'func run() {{\n{lines}\n}}\n')
    fixtures = {'go.mod': 'module example.org/sample\n\ngo 1.20\n', 'input.go': program}
    rows = [proposal('Inspect Go error handling', 'Go error handling', ['.'], fixtures),
            proposal('Inspect a Go module and its packages', 'Go package traversal', ['./...'], fixtures)]
    for f in ('-blank', '--blank', '-asserts', '--asserts', '-verbose', '--verbose'):
        if options.get(f) == [()]:
            rows.append(proposal('Inspect a Go error policy', f'Go error policy {f}', [f, '.'], fixtures))
    exclude = next((f for f in ('-exclude', '--exclude') if options.get(f) not in ([()], None)), None)
    if exclude:
        rows.append(proposal('Apply an excluded function list', 'Go function exclusions',
                             [exclude, 'exclusions.txt', '.'],
                             {**fixtures, 'exclusions.txt': 'example.org/sample.returnsError\n'}))
    methods = '''package sample
import "example.org/sample/helper"
type base interface { Finish() error }
type middle interface { base; Reset() error }
type outer interface { middle }
type value struct{}
type nested struct { item *value }
func (value) Finish() error { return nil }
func (*value) Reset() error { return nil }
func check(v *value, x outer, list []*value, store nested) {
    v.Finish()
    v.Reset()
    (*value).Reset(v)
    x.Finish()
    x.Reset()
    store.item.Finish()
    list[0].Reset()
    helper.Process(v)
}
'''
    helper = 'package helper\nfunc Process(value interface{}) error { return nil }\n'
    typed = {'go.mod': fixtures['go.mod'], 'methods.go': methods, 'helper/operate.go': helper}
    rows.append(proposal('Inspect function calls and methods through embedded interfaces',
                         'Go method error checking', ['.'], typed))
    if exclude:
        exclusions = ('// Ignore documented sample calls\n\n'
                      '(example.org/sample.value).Finish\n'
                      '(*example.org/sample.value).Reset\n'
                      '(example.org/sample.base).Finish\n'
                      'example.org/sample/helper.Process(*example.org/sample.value)\n')
        rows.append({'name': 'Compare method and argument exclusions with the default policy',
                     'category': 'Go method exclusions',
                     'steps': [{'argv': ['.']}, {'argv': [exclude, 'symbols.txt', '.']}],
                     'files': {**typed, 'symbols.txt': exclusions},
                     '_provenance': {'kind': 'generated', 'input_family': 'Go method exclusions', 'contrast': True}})
        for flag in ('-excludeonly', '--excludeonly'):
            if options.get(flag) == [()]:
                rows.append(proposal('Use only exclusions from a supplied file', 'Go exclusive policy',
                                     [flag, exclude, 'symbols.txt', '.'],
                                     {**typed, 'symbols.txt': exclusions}))
        if turn % 4 == 0:
            rows.append(proposal('Report a missing exclusion list', 'Go exclusion errors',
                                 [exclude, 'missing.txt', '.'], typed))
    extra_files = {
        'generated.go': '// Code generated for a local test. DO NOT EDIT.\n'
                        'package sample\nfunc generated() { returnsError() }\n',
        'test_file_test.go': 'package sample\nfunc helper() { returnsError() }\n',
        'with_tag.go': '//go:build sampletag\n\npackage sample\nfunc tagged() { returnsError() }\n',
    }
    for name, path in [('ignoretests', 'test_file_test.go'), ('ignoregenerated', 'generated.go'),
                       ('tags', 'with_tag.go')]:
        flag = next((flag for flag in ('-' + name, '--' + name) if flag in options), None)
        if flag:
            argv = [flag, *(['sampletag'] if name == 'tags' else []), '.']
            rows.append({'name': 'Compare the file set with ' + flag, 'category': 'Go file selection ' + name,
                         'steps': [{'argv': ['.']}, {'argv': argv}], 'files': {**fixtures, path: extra_files[path]},
                         '_provenance': {'kind': 'generated', 'input_family': 'Go file selection', 'contrast': True}})
    for name, operand in [('ignore', 'helper:Process'), ('ignorepkg', 'example.org/sample/helper'),
                          ('mod', 'readonly')]:
        flag = next((flag for flag in ('-' + name, '--' + name) if flag in options), None)
        if flag:
            rows.append(proposal('Inspect method fixtures with ' + flag, 'Go package exclusions',
                                 [flag, operand, '.'], typed))
    expressions = '''package sample
type failure struct{}
func (*failure) Error() string { return "local sample" }
func problem() *failure { return nil }
func operation() error { return nil }
func pair() (int, error) { return 0, nil }
func pointerPair() (int, *failure) { return 0, nil }
func consume(value interface{}) {}
var shared interface{} = 1
var _, good = shared.(int)
var untouched int
var _, _ = pair()
var _, _ = pointerPair()
func analyze() {
    operation(); operation()
    _, _ = shared.(int)
    _, _ = 1, operation()
    value, _ := pair()
    _ = value
    _, _ = pair()
    problem()
    copy([]byte{}, []byte{})
    var ordinary int
    ordinary, _ = shared.(int), shared.(int)
    consume(ordinary)
    consume(shared.(int))
    switch shared.(type) {
    case int:
        consume(shared)
    }
}
'''
    values = {'go.mod': fixtures['go.mod'], 'expressions.go': expressions}
    modes = tuple(flag for flag in ('-blank', '-asserts', '-verbose') if flag in options)
    rows.append(proposal('Inspect declarations and nested assignment forms in valid Go',
                         'Go assignment expressions', [*modes, '.'], values))
    rows.append(proposal('Inspect repeated ignored errors in more than one local package file',
                         'Go error report ordering', ['.'], {**values, 'input.go': program}))
    if '-ignore' in options:
        rows.append(proposal('Apply an unqualified function exclusion expression',
                             'Go unqualified exclusions', ['-ignore', 'operation', '.'], values))
        rows.append(proposal('Report invalid syntax in an exclusion expression',
                             'Go exclusion option errors', ['-ignore', '[', '.'], values))
        rows.append(proposal('Treat an empty exclusion expression as the default',
                             'Go empty exclusions', ['-ignore', '', '.'], values))
    if exclude:
        oversized = {'base64': base64.b64encode(b'x' * 65536).decode()}
        rows.insert(0, proposal('Report an exclusion rule beyond the scanner record limit',
                                'Go exclusion file boundary', [exclude, 'symbols.txt', '.'],
                                {**fixtures, 'symbols.txt': oversized}))
        standard = '''package sample
import (
    "io"
    "os"
    "strings"
)
func copyOutput() {
    io.Copy(os.Stdout, strings.NewReader("local"))
    io.Copy(os.Stderr, strings.NewReader("local"))
}
'''
        rows.append({'name': 'Check argument-specific exclusions for the standard output streams',
                     'category': 'Go argument exclusions',
                     'steps': [{'argv': ['.'], 'timeout_seconds': 15},
                               {'argv': [exclude, 'symbols.txt', '.'], 'timeout_seconds': 15}],
                     'files': {'go.mod': fixtures['go.mod'], 'io.go': standard,
                               'symbols.txt': 'io.Copy(os.Stdout)\nio.Copy(os.Stderr)\n'},
                     '_provenance': {'kind': 'generated', 'input_family': 'Go argument exclusions'}})
    return rows


def go_test_streams(options, turn):
    rows = []
    layouts = (('pass', 'pass', 'skip'), ('pass', 'fail', 'skip'), ('pass', 'pass', 'pass'),
               ('fail', 'skip', 'fail'), ('skip', 'skip', 'skip'))
    switches = [flag for flag in ('-all', '-pass', '-skip', '-follow', '-notests', '-smallscreen')
                if options.get(flag) == [()]]
    for index, outcomes in enumerate(layouts):
        records = []
        package = 'example.invalid/workspace/data'
        for task, outcome in zip(('TestRows', 'TestGrouping/Subcase', 'TestEmpty'), outcomes, strict=True):
            for action in ('run', 'output', outcome):
                event = {'Time': '2026-01-01T10:00:00Z', 'Package': package, 'Test': task, 'Action': action}
                if action == 'output':
                    detail = 'comparison failed' if outcome == 'fail' else 'sample checked'
                    event['Output'] = f'    data_test.go:12: {detail}\n'
                if action == outcome:
                    event['Elapsed'] = (index + 2) / 100
                records.append(event)
        records.append({'Time': '2026-01-01T10:00:01Z', 'Package': package,
                        'Action': 'fail' if 'fail' in outcomes else 'pass', 'Elapsed': 0.21})
        body = ''.join(json.dumps(event) + '\n' for event in records)
        flag_sets = [[], *[[flag] for flag in switches]]
        flags = flag_sets[(turn + index) % len(flag_sets)]
        if '-file' in options and (turn + index) % 2:
            rows.append(proposal('Summarize a local JSON test event file', 'Go test event file',
                                 [*flags, '-file=tests.jsonl'], {'tests.jsonl': body}))
        else:
            rows.append(proposal('Summarize passing, failing and skipped test events', 'Go test event stream',
                                 flags, {}, body))
        if index == turn % len(layouts):
            other = 'example.invalid/workspace/alpha'
            extra = [
                {'Package':other,'Action':'start'},
                {'Package':other,'Action':'run','Test':'TestParallel'},
                {'Package':other,'Action':'pause','Test':'TestParallel'},
                {'Package':other,'Action':'cont','Test':'TestParallel'},
                {'Package':other,'Action':'pass','Test':'TestParallel','Elapsed':0.04},
                {'Package':other,'Action':'output','Output':'coverage: 87.5% of statements\n'},
                {'Package':other,'Action':'pass','Elapsed':1.21},
                {'Package':'example.invalid/workspace/empty','Action':'output',
                 'Output':'?   \texample.invalid/workspace/empty\t[no test files]\n'},
                {'Package':'example.invalid/workspace/empty','Action':'skip','Elapsed':0.01},
            ]
            combined = body + ''.join(json.dumps(dict(event,Time='2026-01-01T10:00:02Z')) + '\n' for event in extra)
            for style in ('plain','markdown','basic'):
                extra_flags = [f'-format={style}'] if '-format' in options else []
                if '-sort' in options:
                    extra_flags.append('-sort=' + ('name','elapsed','cover')[turn % 3])
                rows.append(proposal('Summarize multiple packages with different durations and coverage',
                                     'Go test package ordering', extra_flags, {}, combined))
            if '-slow' in options:
                rows.append(proposal('Filter tests using a threshold between two durations', 'Go slow test threshold',
                                     ['-slow=35','-all'], {}, combined))
            if '-notests' in options:
                rows.append(proposal('Include a package that declares no test files', 'Go package without tests',
                                     ['-notests'], {}, combined))
            if '-follow' in options:
                rows.append(proposal('Print event log lines from more than one package', 'Go test live output',
                                     ['-follow'], {}, combined))
    broken = ('# example.invalid/workspace/error\n'
              './sample.go:8:3: undefined: sampleIdentifier\n'
              '{"Action":"build-fail","ImportPath":"example.invalid/workspace/error"}\n')
    rows.append(proposal('Show a synthetic Go compilation error before the test phase', 'Go test build error',
                         [], {}, broken))
    return rows


def wsdl_sources(options, turn):
    if '-o' not in options or '-p' not in options:
        return []
    rows = []
    for index, (name, kind) in enumerate((('Label', 'string'), ('Count', 'int'), ('Enabled', 'boolean'),
                                          ('Time', 'dateTime'), ('Balance', 'decimal'), ('Data', 'base64Binary'))):
        many = ('', ' minOccurs="0"', ' minOccurs="0" maxOccurs="unbounded"')[(turn + index) % 3]
        fixture = f'''<?xml version="1.0"?>
<definitions name="Sample" targetNamespace="urn:sample" xmlns="http://schemas.xmlsoap.org/wsdl/"
    xmlns:tns="urn:sample" xmlns:xsd="http://www.w3.org/2001/XMLSchema">
  <types><xsd:schema targetNamespace="urn:sample">
    <xsd:complexType name="SampleRecord"><xsd:sequence>
      <xsd:element name="{name}" type="xsd:{kind}"{many}/>
    </xsd:sequence></xsd:complexType>
    <xsd:element name="Sample" type="tns:SampleRecord"/>
  </xsd:schema></types>
  <message name="SampleRequest"><part name="item" element="tns:Sample"/></message>
  <portType name="SamplePort"><operation name="Record"><input message="tns:SampleRequest"/></operation></portType>
</definitions>
'''
        flags = ['-make-public=false'] if '-make-public' in options and (turn + index) % 2 else []
        rows.append({'name': f'Generate a local Go type for WSDL field {name}', 'category': 'WSDL field types',
                     'steps': [{'argv': [*flags, '-o', 'service.go', '-p', 'sample', 'fixture.wsdl']}],
                     'watch': {'sample/service.go': 'content', 'sample/serverservice.go': 'content'},
                     'files': {'fixture.wsdl': fixture}, 'workspace_paths': True,
                     '_provenance': {'kind': 'generated', 'input_family': 'WSDL occurrence and scalar types',
                                     'semantic_facet': f'wsdl:{kind}:{many}:{bool(flags)}'}})
    return rows


def go_analysis_inputs(turn, *, wrapping):
    module = 'module example.invalid/sample\n\ngo 1.20\n'
    if wrapping:
        module += ('\nrequire example.invalid/support v0.0.0\n'
                   'replace example.invalid/support => ./support\n')
        support = {'support/go.mod': 'module example.invalid/support\n\ngo 1.20\n',
                   'support/source.go': 'package support\nimport "errors"\n'
                                        'func Read() error { return errors.New("sample input") }\n'}
        examples = (
            'return support.Read()',
            'err := support.Read(); return err',
            'if err := support.Read(); err != nil { return err }; return nil',
            'if err := support.Read(); err != nil { return fmt.Errorf("read sample: %w", err) }; return nil',
            'err := support.Read(); return fmt.Errorf("sample: %v", err)',
            'err := support.Read(); wrapped := fmt.Errorf("sample: %w", err); return wrapped',
        )
        programs = [('wrap', 'package sample\nimport "example.invalid/support"\n' +
                     ('import "fmt"\n' if 'fmt.' in body else '') + 'func Reader() error { ' + body + ' }\n')
                    for body in examples]
        arguments = [[], ['-json']]
    else:
        support = {}
        programs = [
            ('single switch', '''package sample
func check(n int) bool {
    switch n { case 1: return true }
    return false
}
'''),
            ('nested condition', '''package sample
func check(n int) bool {
    if n > 4 { return true } else { return false }
}
'''),
            ('formatting', '''package sample
import "fmt"
func label(s string) string {
    return fmt.Sprintf("%s", s)
}
'''),
            ('iteration value', '''package sample
func collect(rows []int) []int {
    result := []int{}
    for _, v := range rows {
        result = append(result, v)
    }
    return result
}
'''),
            ('logical constants', '''package sample
func check(value bool) bool {
    return value == true
}
'''),
        ]
        arguments = [['check'], ['check', '-enableAll'], ['check', '-disable=commentFormatting']]
    rows = []
    for i, (label, source) in enumerate(programs):
        flags = arguments[(turn + i) % len(arguments)]
        files = {'go.mod':module, 'sample.go':source, **support}
        rows.append({'name':'Analyze a synthetic Go project with ' + label, 'category':'Go source analysis ' + label,
                     'steps':[{'argv':[*flags, './...'], 'timeout_seconds':18}], 'files':files,
                     'workspace_paths':True,
                     '_provenance':{'kind':'generated','input_family':'Go source analysis and reporting'}})
    return rows


def source_code_inputs(docs, help_text, options, turn):
    content = '\n'.join(docs.values()) + '\n' + help_text
    if re.search(r'summariz\w+\s+`?go test|analyz\w+\s+and summariz\w+\s+`?go test', content, re.I):
        return go_test_streams(options, turn)
    if re.search(r'Usage:\s+\S+\s+\[options\]\s+\S+\.wsdl\b', content, re.I):
        return wsdl_sources(options, turn)
    if re.search(r'(?:returned errors|errors returned)[^\n]{0,100}\b(?:external|packages?)\b', content, re.I):
        return go_analysis_inputs(turn, wrapping=True)
    if re.search(r'\bgo-critic\b', content, re.I) and re.search(r'\b(?:linter|checks?)\b', content, re.I):
        return go_analysis_inputs(turn, wrapping=False)
    if not re.search(r'\bGo\s+(?:source|code|files|packages)|\*\.go\b', content, re.I):
        return []
    if re.search(r'\b(?:clones?|cloned|duplicate code)\b', content, re.I):
        return clone_inputs(options, turn)
    if re.search(r'(?:ignored|unchecked|unhandled) errors|errors? (?:that (?:are|were) )?ignored', content, re.I):
        return error_inputs(options, turn)
    return []
