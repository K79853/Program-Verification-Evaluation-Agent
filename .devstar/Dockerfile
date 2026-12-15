ARG DOCKER_CLI_IMAGE=docker:27-cli
ARG CONTROLLER_BASE=python:3.12-bookworm@sha256:d1f53c761efb83cc3c238a8ee02e85384c7482f2b282fcbc817e5a38e3d55cd7
FROM ${DOCKER_CLI_IMAGE} AS docker-cli
FROM ${CONTROLLER_BASE}

ENV PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY .devstar/terminal-deps.sh /tmp/terminal-deps.sh
RUN sh /tmp/terminal-deps.sh && rm /tmp/terminal-deps.sh

WORKDIR /opt/program-verification
COPY requirements.txt requirements-eval.lock.txt ./
RUN python3 -c 'from importlib.metadata import version; assert version("programbench") == "1.2.5"' \
    || timeout -k 3 40 python3 -m pip install --disable-pip-version-check --retries 1 --timeout 8 -r requirements.txt \
    || python3 -m pip install --disable-pip-version-check --index-url https://pypi.tuna.tsinghua.edu.cn/simple --retries 2 -r requirements.txt \
    || python3 -m pip install --disable-pip-version-check --index-url https://mirrors.cloud.tencent.com/pypi/simple --retries 2 -r requirements.txt

COPY verification ./verification
COPY manifests ./manifests
COPY .devstar/agent.json .devstar/entrypoint.sh .devstar/Dockerfile.native ./.devstar/
CMD ["sleep", "infinity"]
