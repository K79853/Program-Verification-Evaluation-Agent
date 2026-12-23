#!/bin/sh
# DevStar's terminal initialization installs these before invoking the Agent.
# Use the image's signed Debian sources and keep its runtime settings intact.
set -eu

export DEBIAN_FRONTEND=noninteractive
packages="${*:-bash git sudo curl xz-utils liblzo2-2 e2fsprogs util-linux ca-certificates}"
install_tools() {
    timeout -k 3 30 apt-get "$@" -o Acquire::Retries=0 -o Acquire::http::Timeout=8 update --error-on=any &&
    timeout -k 3 90 apt-get "$@" -o Acquire::Retries=1 -o Acquire::http::Timeout=12 install -y --no-install-recommends $packages
}
# Preserve Signed-By and suites. Never replace an operator's custom apt source.
sources=/etc/apt/sources.list.d/debian.sources
installed=no
if [ -s "$sources" ] && grep -q '://deb.debian.org/' "$sources"; then
    for mirror in mirrors.cloud.tencent.com mirrors.tuna.tsinghua.edu.cn; do
        sed -E "s|https?://deb.debian.org/|https://$mirror/|g" "$sources" >/tmp/agent.sources
        if install_tools -o Dir::Etc::sourcelist=/tmp/agent.sources -o Dir::Etc::sourceparts=-; then
            installed=yes
            break
        fi
    done
    rm -f /tmp/agent.sources
fi
[ "$installed" = yes ] || install_tools
if [ "$#" -eq 0 ]; then
    for tool in bash git sudo curl xz mke2fs setpriv; do command -v "$tool" || exit 1; done
    dpkg-query -W liblzo2-2
fi
rm -rf /var/lib/apt/lists/*
