#!/bin/bash
# Install by atomic rename; rollback by atomic rename of proxy-agent.sh.v1.
# 73 = PM in-process offer; 74 = durable queue receipt; 75 = capacity/guard refusal; 76 = unknown worker custody (do not relaunch).
set -eu
scripts="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)"
exec python3 -IB "$scripts/proxy_dispatch.py" "$@"
