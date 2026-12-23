"""Pin the repository before polling. Only DevStar can supply its ID."""
import os
from pathlib import Path
import re


def repository_id(value):
    if type(value) not in (int, str) or not re.fullmatch('[1-9][0-9]{0,18}', str(value)):
        raise ValueError('DevStar 未提供有效的仓库编号。')
    return int(value)


def requested_scope():
    if os.getenv('DEVSTAR_AGENT_SCOPE_KIND') not in (None, '', 'repository'):
        raise ValueError('此 Agent 只接受仓库级注册。')
    ids = {repository_id(os.environ[key]) for key in ('DEVSTAR_AGENT_SCOPE_REPO_ID', 'WORK_REPO_ID')
           if os.getenv(key)}
    if len(ids) > 1:
        raise ValueError('DevStar 实例与工作仓库编号不一致。')
    # The instance token already identifies a repository-scoped installation.
    scope = {'kind': 'repository'}
    if ids:
        scope['repo_id'] = ids.pop()
    return scope


def bind(request, response):
    # Some older servers omit scope in the acknowledgement. In that case a
    # preconfigured positive ID is mandatory. Never infer it from an event.
    if response is not None and not isinstance(response, dict):
        raise ValueError('DevStar 注册响应无效。')
    scope = (response or {}).get('scope', request)
    if not isinstance(scope, dict) or scope.get('kind') != 'repository':
        raise ValueError('DevStar 注册响应缺少仓库范围。')
    actual = repository_id(scope.get('repo_id'))
    if request.get('repo_id', actual) != actual:
        raise ValueError('DevStar 注册返回的仓库与实例配置不一致。')
    os.environ['DEVSTAR_AGENT_SCOPE_REPO_ID'] = str(actual)
    return actual


def check_repositories(event, body):
    expected = repository_id(os.environ['DEVSTAR_AGENT_SCOPE_REPO_ID'])
    items = [body.get('repository') or {}, event.get('repository') or {}]
    native = body.get('runtime_task') or body.get('task') or {}
    if native.get('phase') == 'native':
        items.append(native.get('repository') or {})
    ids = {repository_id(item['id']) for item in items if 'id' in item}
    names = {item['full_name'] for item in items if item.get('full_name')}
    if ids != {expected} or len(names) > 1:
        raise ValueError('请求与此 Agent 注册的仓库不一致。')
    return expected


def ready(repo_id):
    print(f'DevStar 已注册仓库 {repo_id}。', flush=True)
    if path := os.getenv('VE_READY_FILE'):
        Path(path).write_text(str(os.getpid()))
