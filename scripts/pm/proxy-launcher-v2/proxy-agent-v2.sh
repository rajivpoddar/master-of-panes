#!/bin/bash
# Opt-in only until CTO review and an explicitly scoped canary. Do not edit in place.
# 73 = PM in-process offer; 74 = durable queue receipt; 75 = capacity/guard refusal.
set -eu
scripts="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)"
if [[ "${PROXY_LAUNCHER_V2:-0}" == 1 ]]; then
    exec python3 -IB "$scripts/proxy_launcher.py" "$@"
fi
if [[ "${0##*/}" == proxy-agent-v2.sh ]]; then
    if [[ -x "$scripts/proxy-agent.sh" ]]; then
        exec "$scripts/proxy-agent.sh" "$@"
    fi
    exec "$scripts/../shared-assets/claude/scripts/proxy-agent.sh" "$@"
fi
exec "$scripts/proxy-agent.sh.v1" "$@"
