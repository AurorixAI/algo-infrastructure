#!/usr/bin/env bash
# R1-A (ALGO-74), part И: the probe of the nginx files (conf.d) on a LOCAL nginx of the server's version (nginx:1.27-alpine) with stubs in place of the
# services. Every check prints «expectation -> fact»; the exit code is 0 only if all of them hold. Nothing here touches stage or production.
#
#   scripts/nginx_probe.sh                      # local run (needs Docker, python3, openssl; ~2-3 minutes)
#   PROBE_CONF_DIR=/path/to/conf.d scripts/nginx_probe.sh      # another set of the three files (the release folder)
#   PROBE_BASE_REF=origin/CEO scripts/nginx_probe.sh           # nginx starts on the files of this git ref and is RELOADED to the new ones (as on deploy); «none» = no reload step
#   PROBE_TARGET=127.0.0.1:443 PROBE_HOSTS="stage.algolab.me" scripts/nginx_probe.sh   # LIVE: an already running nginx (no flood, a few single requests: headers, status)
#
# Containers (exact names, removed on exit): r1i-nginx, r1i-stub, network r1i-net. Work files: $PROBE_WORK
# (default artifacts/money1-stage/.cache/r1-infra/probe next to the repository). Variables: PROBE_IMAGE, PROBE_TOL (±requests, default 2), PROBE_INSECURE=1 (live: do not verify the certificate).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 2; }
if [ -z "${PROBE_TARGET:-}" ]; then
  command -v docker >/dev/null || { echo "docker is required (or set PROBE_TARGET for the live mode)" >&2; exit 2; }
  command -v openssl >/dev/null || { echo "openssl is required" >&2; exit 2; }
fi
exec python3 "$HERE/nginx_probe.py" "$@"
