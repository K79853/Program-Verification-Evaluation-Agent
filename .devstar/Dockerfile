ARG DOCKER_CLI_IMAGE=docker:27-cli
ARG CONTROLLER_BASE=python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
FROM ${DOCKER_CLI_IMAGE} AS docker-cli
FROM ${CONTROLLER_BASE}

ENV PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY .devstar/terminal-deps.sh /tmp/terminal-deps.sh
RUN sh /tmp/terminal-deps.sh && rm /tmp/terminal-deps.sh

WORKDIR /opt/program-verification
COPY requirements.txt requirements-eval.lock.txt ./
RUN python3 -c 'from importlib.metadata import version; assert version("programbench") == "1.2.5"' \
    || timeout -k 3 55 python3 -m pip install --disable-pip-version-check --retries 1 --timeout 8 -r requirements.txt --index-url https://pypi.tuna.tsinghua.edu.cn/simple \
    || timeout -k 3 55 python3 -m pip install --disable-pip-version-check --retries 1 --timeout 8 -r requirements.txt --index-url https://mirrors.cloud.tencent.com/pypi/simple \
    || timeout -k 3 55 python3 -m pip install --disable-pip-version-check --retries 1 --timeout 8 -r requirements.txt

COPY verification ./verification
COPY manifests ./manifests
COPY .devstar/agent.json .devstar/entrypoint.sh .devstar/Dockerfile.native .devstar/terminal-deps.sh ./.devstar/
CMD ["sleep", "infinity"]
