#!/bin/sh
# DevStar's terminal initialization installs these before invoking the Agent.
# Use the image's signed Debian sources and keep its runtime settings intact.
set -eu
if command -v bash >/dev/null && command -v git >/dev/null && command -v sudo >/dev/null; then
    exit 0
fi
export DEBIAN_FRONTEND=noninteractive
install_tools() {
    timeout -k 3 30 apt-get "$@" -o Acquire::Retries=0 -o Acquire::http::Timeout=8 update --error-on=any &&
    timeout -k 3 90 apt-get "$@" -o Acquire::Retries=1 -o Acquire::http::Timeout=12 install -y --no-install-recommends bash git sudo
}
if ! install_tools; then
    # Use a transient sources file, keeping Signed-By and suites unchanged.
    sources=/etc/apt/sources.list.d/debian.sources
    test -s "$sources"
    for mirror in mirrors.cloud.tencent.com mirrors.tuna.tsinghua.edu.cn; do
        sed "s|http://deb.debian.org/|https://$mirror/|g" "$sources" >/tmp/agent.sources
        if install_tools -o Dir::Etc::sourcelist=/tmp/agent.sources -o Dir::Etc::sourceparts=-; then
            break
        fi
    done
    rm -f /tmp/agent.sources
fi
command -v bash && command -v git && command -v sudo || exit 1
rm -rf /var/lib/apt/lists/*
