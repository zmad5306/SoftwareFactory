#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="/etc/vibefab-maintenance.env"
STATE_DIR="/var/lib/vibefab-maintenance"
LOG_DIR="/var/log/vibefab-maintenance"
MARKER_FILE="${STATE_DIR}/pending-postboot.json"
POST_LOG="${LOG_DIR}/last-postboot.log"

mkdir -p "${STATE_DIR}" "${LOG_DIR}"
exec > >(tee "${POST_LOG}") 2>&1

if [[ ! -f "${MARKER_FILE}" ]]; then
    exit 0
fi

if [[ -f "${ENV_FILE}" ]]; then
    # shellcheck disable=SC1090
    source "${ENV_FILE}"
fi

HC_PING_URL="${HC_PING_URL:-}"
VIBEFAB_API_URL="${VIBEFAB_API_URL:-http://127.0.0.1:8420}"
VIBEFAB_USER="${VIBEFAB_USER:-}"
POST_BOOT_WAIT_SECONDS="${POST_BOOT_WAIT_SECONDS:-300}"

log() {
    printf "[%s] %s\n" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

hc_ping() {
    local suffix="$1"
    local body="${2:-}"
    if [[ -z "${HC_PING_URL}" || "${HC_PING_URL}" == *"REPLACE_WITH_UUID"* ]]; then
        log "WARN: HC_PING_URL not configured in ${ENV_FILE}; skipping healthchecks.io ping (${suffix:-success})"
        return 0
    fi
    local url="${HC_PING_URL%/}${suffix}"
    if [[ -n "${body}" ]]; then
        curl -fsS -m 15 --retry 5 --retry-delay 5 --data-raw "${body}" "${url}" >/dev/null || log "WARN: healthchecks ping failed: ${url}"
    else
        curl -fsS -m 15 --retry 5 --retry-delay 5 "${url}" >/dev/null || log "WARN: healthchecks ping failed: ${url}"
    fi
}

on_error() {
    local rc=$?
    local line=$1
    log "ERROR: Post-reboot verification failed at line ${line} (exit ${rc})"
    rm -f "${MARKER_FILE}"
    local tail_log
    tail_log="$(tail -c 8000 "${POST_LOG}" 2>/dev/null || true)"
    hc_ping "/fail" "Host: $(hostname)
Stage: post-reboot daemon restart (line ${line}, exit ${rc})
Kernel: $(uname -r)

${tail_log}"
    exit "${rc}"
}
trap 'on_error $LINENO' ERR

log "=== VibeFab Post-Reboot Verification Started on $(hostname) (kernel $(uname -r)) ==="

# Wait for vibefab-ui.service API to come online
WAIT_START="$(date +%s)"
NUDGED_UI=0
while true; do
    if curl -fsS -m 5 "${VIBEFAB_API_URL}/api/overview" >/dev/null 2>&1; then
        log "VibeFab UI API is online at ${VIBEFAB_API_URL}."
        break
    fi

    ELAPSED="$(( $(date +%s) - WAIT_START ))"
    if (( ELAPSED >= 30 && NUDGED_UI == 0 )); then
        NUDGED_UI=1
        if [[ -n "${VIBEFAB_USER}" && "${VIBEFAB_USER}" != "REPLACE_WITH_USER" ]]; then
            log "VibeFab UI not up after 30s; explicitly starting vibefab-ui.service for user ${VIBEFAB_USER}..."
            USER_UID="$(id -u "${VIBEFAB_USER}")"
            runuser -u "${VIBEFAB_USER}" -- env "XDG_RUNTIME_DIR=/run/user/${USER_UID}" systemctl --user start vibefab-ui.service || true
        else
            log "WARN: VIBEFAB_USER is not configured in ${ENV_FILE}; cannot explicitly start vibefab-ui.service."
        fi
    fi

    if (( ELAPSED >= POST_BOOT_WAIT_SECONDS )); then
        log "ERROR: Timed out after ${ELAPSED}s waiting for VibeFab UI at ${VIBEFAB_API_URL}."
        false
    fi
    sleep 5
done

# Restart the VibeFab daemon and verify running == true
log "Starting VibeFab daemon via ${VIBEFAB_API_URL}/api/actions/daemon/start ..."
START_RESP="$(curl -fsS -m 15 -X POST "${VIBEFAB_API_URL}/api/actions/daemon/start" -H "Content-Type: application/json" -d "{}")"
log "Daemon start response: ${START_RESP}"

DAEMON_SUMMARY="$(python3 - "${START_RESP}" << "PY"
import json, sys
data = json.loads(sys.argv[1])
if not data.get("running"):
    print("NOT_RUNNING", file=sys.stderr)
    sys.exit(1)
print("running={} profile={} interval={}s".format(data.get("running"), data.get("profile"), data.get("interval_seconds")))
PY
)"
log "Confirmed daemon active: ${DAEMON_SUMMARY}"

SUMMARY_BODY="$(python3 - "${MARKER_FILE}" "${DAEMON_SUMMARY}" "$(hostname)" "$(uname -r)" "$(uptime -p 2>/dev/null || uptime)" << "PY"
import json, sys
marker_path, daemon_summary, host, new_kernel, up = sys.argv[1:6]
with open(marker_path, encoding="utf-8") as fh:
    m = json.load(fh)
lines = [
    f"Weekly maintenance succeeded on {host}",
    "Started: {}".format(m.get("started_at")),
    "Drain wait: {}s".format(m.get("drain_seconds")),
    "Apt packages upgraded: {}".format(m.get("apt_upgradable_count")),
    "Kernel: {} -> {}".format(m.get("pre_reboot_kernel"), new_kernel),
    f"Uptime: {up}",
    f"VibeFab daemon: {daemon_summary}",
]
print("\n".join(lines))
PY
)"

rm -f "${MARKER_FILE}"
log "Sending Healthchecks.io success ping..."
hc_ping "" "${SUMMARY_BODY}"
log "=== VibeFab Weekly Maintenance Complete ==="
