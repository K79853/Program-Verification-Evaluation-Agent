"""Execution daemon capabilities. A Pod need not be a Docker container."""
import os
from pathlib import Path
import re
import subprocess


def in_pod():
    return bool(os.environ.get('KUBERNETES_SERVICE_HOST') or
                Path('/var/run/secrets/kubernetes.io/serviceaccount/namespace').is_file())


class EngineUnavailable(ValueError):
    """Infrastructure failure before running any candidate code."""


def select_endpoint():
    # A platform may mount only the dedicated engine's socket directory.
    # Do not scan the node, use Kubernetes credentials or override Docker config.
    if (os.getenv('DOCKER_HOST') or os.getenv('DOCKER_CONTEXT') or os.getenv('DOCKER_CONFIG')
            or (Path.home() / '.docker/config.json').exists() or Path('/var/run/docker.sock').exists()):
        return
    for path in (Path('/run/devstar/docker/docker.sock'), Path(f'/run/user/{os.getuid()}/docker.sock')):
        if path.is_socket() and not path.is_symlink() and path.stat().st_uid in (0, os.getuid()):
            os.environ['DOCKER_HOST'] = 'unix://' + str(path)
            return


def check_engine():
    try:
        select_endpoint()
        result = subprocess.run(['docker', 'version', '--format', '{{.Server.Version}}'],
                                capture_output=True, check=True, timeout=8, text=True)
    except (OSError, subprocess.SubprocessError):
        hint = ('请平台为此 Pod 提供独立的 Docker 执行服务。' if in_pod()
                else '请平台检查 Docker 服务、套接字挂载和访问权限。')
        raise EngineUnavailable('无法连接隔离执行引擎，未执行候选代码。' + hint) from None
    match = re.fullmatch(r'(\d+)\.\d+[.\w+-]*', result.stdout.strip())
    if not match or int(match[1]) < 26:
        raise EngineUnavailable('隔离执行服务需要 Docker Engine 26 或更高版本。')
    return result.stdout.strip()


def backend():
    mode = os.getenv('VE_EXECUTOR', 'auto')
    if mode not in {'auto', 'docker', 'uml'}:
        raise EngineUnavailable('VE_EXECUTOR 必须为 auto、docker 或 uml。')
    if mode != 'uml':
        try:
            check_engine()
            return 'docker'
        except EngineUnavailable:
            if (mode == 'docker' or not in_pod() or os.getenv('DOCKER_HOST')
                    or os.getenv('DOCKER_CONTEXT') or Path('/var/run/docker.sock').exists()):
                raise
    if os.uname().machine != 'x86_64' or os.geteuid() != 0:
        raise EngineUnavailable('此 Pod 无法提供 x86_64 User-mode Linux 隔离执行，未执行候选代码。')
    return 'uml'


def status():
    platform = 'Kubernetes Pod' if in_pod() else 'Agent'
    try:
        if backend() == 'uml':
            return f'{platform} 选择 User-mode Linux 隔离执行，任务开始时验证启动。'
        return f'{platform} 可连接 Docker Engine {check_engine()}。'
    except ValueError as error:
        return str(error)


def bridge_options(version, *, internal):
    # Explicit per-network MTU also works with a remote daemon or Pods with
    # service links disabled. Do not change the daemon or any shared bridge.
    mtu = os.getenv('VE_NETWORK_MTU', '1350')
    if not re.fullmatch(r'[0-9]{4}', mtu) or not 1200 <= int(mtu) <= 9000:
        raise ValueError('VE_NETWORK_MTU 必须在 1200 到 9000 之间。')
    args = ['--opt', 'com.docker.network.driver.mtu=' + mtu]
    if internal:
        # Keep the bridge without a host gateway address on pre-28 engines.
        mode = ('gateway_mode_ipv4=isolated' if int(version.split('.')[0]) >= 28
                else 'inhibit_ipv4=true')
        args += ['--internal', '--opt', 'com.docker.network.bridge.' + mode]
    return args


def pull_error(stderr):
    # Docker diagnostics can contain registry/proxy credentials.
    detail = (stderr or b'').lower()
    if b'tls handshake timeout' in detail:
        return '镜像仓库 TLS 握手超时。请平台核对执行引擎的出网、代理和网卡 MTU。'
    if b'no such host' in detail or b'name resolution' in detail:
        return '执行引擎无法解析镜像仓库域名，请平台检查 DNS。'
    if b'unauthorized' in detail or b'access denied' in detail:
        return '执行引擎无权拉取任务镜像，请平台检查镜像仓库授权。'
    return '执行引擎拉取镜像失败，请平台核对镜像源和出网配置。'
