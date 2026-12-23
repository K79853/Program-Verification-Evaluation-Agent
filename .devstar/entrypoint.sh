#!/bin/sh
set -eu
umask 077
repo="${AGENT_REPO_PATH:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)}"
export AGENT_REPO_PATH="$repo"
export PYTHONPATH="$repo"
export VE_STATE_DIR="${VE_STATE_DIR:-/opt/verification-state}"
export VE_DATA_DIR="${VE_DATA_DIR:-/opt/verification-data/releases/1.2.5-5954a19}"
runtime="${VE_RUNTIME_DIR:-/tmp/verification-runtime}"
module=verification.runtime
pidfile="$runtime/worker.pid"
log="$runtime/runtime.log"
cd "$repo"
mkdir -p "$VE_STATE_DIR" "$runtime"
chmod 700 "$VE_STATE_DIR" "$runtime"
export VE_READY_FILE="$runtime/registered"

# DevStar may invoke the entrypoint more than once for the same container.
exec 9>"$runtime/start.lock"
flock -w 80 9
if [ -s "$pidfile" ]; then
    pid=$(cat "$pidfile")
    if [ -r "/proc/$pid/cmdline" ] && tr '\000' '\n' < "/proc/$pid/cmdline" | grep -Fxq "$module"; then
        test "$(cat "$VE_READY_FILE" 2>/dev/null)" = "$pid"
        exit
    fi
fi

# A background PID alone does not prove the instance has registered.
: >"$VE_READY_FILE"
nohup python3 -u -m "$module" 9>&- >>"$log" 2>&1 </dev/null &
pid=$!
printf '%s\n' "$pid" >"$pidfile"
i=0
while kill -0 "$pid" 2>/dev/null && [ "$i" -lt 75 ]; do
    if [ "$(cat "$VE_READY_FILE")" = "$pid" ]; then
        echo "DevStar Agent registered ($module)."
        exit 0
    fi
    i=$((i+1))
    sleep 1
done
echo "DevStar Agent failed to confirm repository registration. See $log" >&2
exit 1
