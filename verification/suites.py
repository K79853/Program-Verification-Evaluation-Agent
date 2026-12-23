"""Generate input cases, measure the reference, and replay sealed suites."""
import base64
from collections import Counter
import hashlib
from http.client import HTTPException
import json
import re
import ssl
import urllib.error
import urllib.request

from .catalog import retry_after
from .sandbox import probe_many
from .source import safe_path

SCHEMA = 1
REPOSITORY_RUNNER = 'repository-cli-v1'
MAX_REPOSITORY_CASES = 600
MAX_SUITE_BYTES = 6 * 1024 * 1024
MAX_BINARY_FIXTURE = 64 * 1024


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def bounded_text(value, limit):
    if not isinstance(value, str) or '\x00' in value or len(value.encode()) > limit:
        raise ValueError('Invalid or oversized text field.')
    return value


def input_bytes(value):
    return base64.b64decode(value['base64'], validate=True) if isinstance(value, dict) else value.encode()


def bounded_input(value, limit, binary):
    if binary and isinstance(value, dict) and set(value) == {'base64'}:
        encoded = bounded_text(value['base64'], ((limit + 2) // 3) * 4)
        if len(input_bytes(value)) > limit:
            raise ValueError('Binary input exceeds its size limit.')
        return {'base64': encoded}
    return bounded_text(value, limit)


def clean_case(case, *, binary_fixtures=False):
    allowed = {'name', 'category', 'argv', 'stdin', 'files'}
    if binary_fixtures:
        allowed.update(('steps', 'watch', 'stderr_normalizer', 'workspace_paths'))
    if not isinstance(case, dict) or set(case) - allowed:
        raise ValueError('Invalid input fields.')
    name = bounded_text(case['name'], 100)
    category = bounded_text(case['category'], 60)
    sequence = 'steps' in case
    if not name.strip() or not category.strip():
        raise ValueError('Expected a named case and category.')
    invocation = clean_invocation({'argv': case.get('argv', [] if sequence else None), 'stdin': case.get('stdin', '')},
                                  binary_fixtures)
    files = case.get('files', {})
    if not isinstance(files, dict) or len(files) > 4:
        raise ValueError('Too many fixtures.')
    fixtures = {safe_path(name).as_posix(): bounded_input(
                    value, MAX_BINARY_FIXTURE if isinstance(value, dict) else 8192, binary_fixtures)
                for name, value in files.items()}
    if len(files) != len(fixtures):
        raise ValueError('Duplicate fixture path.')
    result = {'name': name, 'category': category, **invocation, 'files': fixtures}
    if sequence:
        if invocation['argv'] or invocation['stdin'] or not isinstance(case['steps'], list) or not 1 <= len(case['steps']) <= 3:
            raise ValueError('Expected 1–3 separate workflow steps.')
        result.update(steps=[clean_invocation(step, True) for step in case['steps']],
                      watch=clean_watch(case.get('watch', {})))
    elif 'watch' in case:
        raise ValueError('File observation requires workflow steps.')
    if 'stderr_normalizer' in case:
        if case['stderr_normalizer'] not in ('diagnostic_timestamp', 'go_log_timestamp', 'rust_panic_pid'):
            raise ValueError('Invalid stderr normalization.')
        result['stderr_normalizer'] = case['stderr_normalizer']
    if 'workspace_paths' in case:
        if type(case['workspace_paths']) is not bool:
            raise ValueError('Invalid workspace path normalization.')
        result['workspace_paths'] = case['workspace_paths']
    return result


def clean_watch(watch):
    if (not isinstance(watch, dict) or len(watch) > 6
            or any(value not in ('presence', 'content', 'paths', 'mode', 'lines') for value in watch.values())):
        raise ValueError('Invalid file observation.')
    paths = {safe_path(path).as_posix(): value for path, value in watch.items()}
    if len(paths) != len(watch):
        raise ValueError('Duplicate observation path.')
    return paths


def clean_invocation(step, binary):
    if not isinstance(step, dict) or set(step) - {'argv', 'stdin', 'stdin_mode', 'stdout', 'interrupt_ms',
                                                  'timeout_seconds', 'address_space_mib'}:
        raise ValueError('Invalid invocation fields.')
    argv = step.get('argv')
    if not isinstance(argv, list) or len(argv) > 16:
        raise ValueError('Invalid argv list.')
    invocation = {'argv': [bounded_text(arg, 800) for arg in argv],
                  'stdin': bounded_input(step.get('stdin', ''), 8192, binary)}
    if 'address_space_mib' in step:
        memory = step['address_space_mib']
        if not binary or type(memory) is not int or not 32 <= memory <= 512:
            raise ValueError('Invalid local address space limit.')
        invocation['address_space_mib'] = memory
    if 'stdout' in step:
        if not binary or step['stdout'] not in ('closed_pipe', 'full_device'):
            raise ValueError('Invalid stdout mode.')
        invocation['stdout'] = step['stdout']
    if 'stdin_mode' in step:
        if not binary or step['stdin_mode'] != 'file':
            raise ValueError('Expected file stdin.')
        invocation['stdin_mode'] = step['stdin_mode']
    for field, lower, upper in (('interrupt_ms', 100, 2000), ('timeout_seconds', 5, 28)):
        if field in step:
            value = step[field]
            if not binary or type(value) is not int or not lower <= value <= upper:
                raise ValueError(f'Invalid bounded invocation setting {field}.')
            invocation[field] = value
    return invocation


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ModelError(ValueError):
    """Only stable, locally defined codes may cross the model boundary."""

    def __init__(self, stage, code):
        self.stage, self.code = stage, code
        super().__init__(f'Model {stage} failed ({code}).')


def model_json(llm, system, prompt, max_tokens=5500, *, timeout=90, trace=None):
    if not all(llm.get(k) for k in ('api_key', 'base_url', 'model')):
        raise ValueError('Configure a model in this repository’s AI API settings before /generate.')
    payload = {'model': llm['model'], 'response_format': {'type': 'json_object'},
        'max_tokens': max_tokens, 'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': prompt}]}
    if llm['model'].startswith('deepseek-'):
        payload['thinking'] = {'type': 'disabled'}
    body = json.dumps(payload).encode()
    request = urllib.request.Request(llm['base_url'].rstrip('/') + '/chat/completions', data=body,
        headers={'Authorization': 'Bearer ' + llm['api_key'], 'Content-Type': 'application/json'}, method='POST')
    if trace is None:
        trace = {}
    limit = 512 * 1024
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            if type(getattr(response, 'status', None)) is int:
                trace['http_status'] = response.status
            data = response.read(limit + 1)
    except urllib.error.HTTPError as error:
        trace['http_status'] = error.code
        with error:
            delay = retry_after(error.headers)
            if delay is not None:
                trace['retry_after_s'] = delay
        raise ModelError('request', f'http_{error.code}') from None
    except (OSError, HTTPException) as error:
        reason = getattr(error, 'reason', error)
        if isinstance(error, ssl.SSLCertVerificationError) or isinstance(reason, ssl.SSLCertVerificationError):
            raise ModelError('request', 'certificate') from None
        code = 'timeout' if isinstance(reason, TimeoutError) else 'connection'
        raise ModelError('request', code) from None
    if len(data) > limit:
        raise ModelError('parse', 'response_too_large')
    try:
        raw = json.loads(data)
        choice = raw['choices'][0]
        if not isinstance(choice, dict):
            raise TypeError
    except (KeyError, IndexError, TypeError, ValueError):
        raise ModelError('parse', 'invalid_envelope') from None
    counts = raw.get('usage')
    usage = {k: counts[k] for k in ('prompt_tokens', 'completion_tokens', 'total_tokens')
             if isinstance(counts, dict) and type(counts.get(k)) is int and 0 <= counts[k] < 2**53}
    if usage:
        trace['usage'] = usage
    finish = choice.get('finish_reason')
    if finish in ('stop', 'length', 'content_filter', 'tool_calls', 'insufficient_system_resource'):
        trace['finish_reason'] = finish
    if finish == 'length':
        raise ModelError('parse', 'truncated')
    if finish == 'content_filter':
        raise ModelError('parse', 'content_filter')
    if finish == 'insufficient_system_resource':
        raise ModelError('request', 'overloaded')
    try:
        content = choice['message']['content']
        if not isinstance(content, str):
            raise TypeError
    except (KeyError, TypeError):
        raise ModelError('parse', 'invalid_envelope') from None
    try:
        obj = json.loads(content)
    except ValueError:
        raise ModelError('parse', 'invalid_json') from None
    if not isinstance(obj, dict):
        raise ModelError('parse', 'expected_object')
    return obj, usage


def trivial_outputs(case):
    if 'watch' in case:
        fixtures = case['files']
        initial = {}
        for name, observation in case['watch'].items():
            if name not in fixtures:
                initial[name] = 'missing'
            elif observation == 'presence':
                initial[name] = 'file'
            elif observation == 'mode':
                initial[name] = 'mode:0644'
            else:
                data = input_bytes(fixtures[name])
                initial[name] = (f'lines:{len(data.splitlines())}' if observation == 'lines'
                                 else 'sha256:' + hashlib.sha256(data).hexdigest())
        if 'steps' in case:
            baselines = ('empty_success', 'empty_failure', 'echo_stdin')
            return {kind: {'steps': [{**trivial_outputs(step)[kind], 'files': initial} for step in case['steps']]}
                    for kind in baselines}
    echoed = '' if 'stdout' in case else base64.b64encode(input_bytes(case['stdin'])).decode()
    baseline = {
        'empty_success': {'exit': 0, 'stdout': '', 'stderr': ''},
        'empty_failure': {'exit': 1, 'stdout': '', 'stderr': ''},
        'echo_stdin': {'exit': 0, 'stdout': echoed, 'stderr': ''},
    }
    if 'watch' in case:
        for value in baseline.values():
            value['files'] = initial
    return baseline


def validate_observation(value, watch=None):
    fields = {'exit', 'stdout', 'stderr'}
    if watch is not None:
        fields.add('files')
    if not isinstance(value, dict) or set(value) != fields or type(value['exit']) is not int or not 0 <= value['exit'] <= 255:
        raise ValueError('Invalid case observation.')
    for key in ('stdout', 'stderr'):
        if len(base64.b64decode(value[key], validate=True)) >= 65536:
            raise ValueError('Oversized expected output.')
    if watch is not None:
        states = value['files']
        if not isinstance(states, dict) or set(states) != set(watch):
            raise ValueError('Expected a state for each watched file.')
        for name, state in states.items():
            states_for_path = {'missing', 'directory', 'other'}
            if watch[name] == 'presence':
                states_for_path.add('file')
            observation = watch[name]
            pattern = {'content':r'sha256:[0-9a-f]{64}', 'paths':r'sha256:[0-9a-f]{64}',
                       'mode':r'mode:[0-7]{4}', 'lines':r'lines:[0-9]{1,7}'}.get(observation)
            if not isinstance(state, str) or (state not in states_for_path and (not pattern or not re.fullmatch(pattern, state))):
                raise ValueError('Invalid expected file state.')


def read_suite(data):
    if len(data) > MAX_SUITE_BYTES:
        raise ValueError('Suite size exceeds 6 MiB.')
    suite = json.loads(data)
    if not isinstance(suite, dict):
        raise ValueError('Expected a suite object.')
    content = {k: v for k, v in suite.items() if k != 'suite_id'}
    if (suite.get('schema_version') != SCHEMA or suite.get('kind') != 'generated_cli'
            or suite.get('runner') != REPOSITORY_RUNNER or not isinstance(suite.get('reference'), dict)
            or not isinstance(suite.get('cases'), list) or not 0 < len(suite['cases']) <= MAX_REPOSITORY_CASES
            or suite.get('suite_id') != hashlib.sha256(canonical(content)).hexdigest()):
        raise ValueError('Generated suite schema or fingerprint mismatch.')
    ids = set()
    for item in suite['cases']:
        case = clean_case(item['input'], binary_fixtures=True)
        if not re.fullmatch('[0-9a-f]{16}', item['id']) or item['id'] in ids:
            raise ValueError('Invalid or repeated case ID.')
        ids.add(item['id'])
        value = item['expected']
        if 'steps' in case:
            if (not isinstance(value, dict) or set(value) != {'steps'} or not isinstance(value['steps'], list)
                    or len(value['steps']) != len(case['steps'])):
                raise ValueError('Expected one observation per workflow step.')
            for step in value['steps']:
                validate_observation(step, case['watch'])
        else:
            validate_observation(value, case.get('watch'))
    return suite


def replay(suite, image, executable, out, candidate):
    rows = []
    families = {}
    observations = (row['observed'] for row in probe_many(image, executable, [item['input'] for item in suite['cases']]))
    for item, actual in zip(suite['cases'], observations, strict=True):
        expected = item['expected']
        status = 'passed' if actual == expected else ('error' if 'error' in actual else 'failed')
        rows.append({'id': item['id'], 'name': item['input']['name'], 'category': item['input']['category'],
                     'status': status, 'actual': actual,
                     'different_fields': [k for k, v in expected.items() if actual.get(k) != v]})
        provenance = item.get('provenance')
        if isinstance(provenance, dict) and provenance.get('semantic_facet'):
            family = provenance.get('input_family')
            if isinstance(family, str):
                families.setdefault(family, Counter())[status] += 1
    counts = Counter(row['status'] for row in rows)
    summary = {'kind': 'generated_cli_replay', 'status': 'incomplete' if counts['error'] else 'scored',
        'passed': counts['passed'], 'total': len(rows), 'counts': dict(counts), 'suite_id': suite['suite_id'],
        'candidate': candidate, 'model_calls': 0, 'cases': rows}
    summary['behavior_families'] = {name: {'passed': hits['passed'], 'total': sum(hits.values())}
                                    for name, hits in sorted(families.items())}
    out.mkdir(parents=True, exist_ok=True)
    temporary = out / 'summary.tmp'
    temporary.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(out / 'summary.json')
    lines = ['# 自生成套件复测', '', f"{counts['passed']}/{len(rows)} 通过，{counts['error']} 个运行错误。",
             f"套件 `{suite['suite_id']}`。", '']
    for name, scores in summary['behavior_families'].items():
        lines.append(f"- {name} 通过 {scores['passed']}/{scores['total']}。")
    lines.extend(['', '每项实际输出与字段差异见 `summary.json`。', ''])
    (out / 'report.md').write_text('\n'.join(lines))
    return summary
