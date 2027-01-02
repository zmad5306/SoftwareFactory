#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="/etc/vibefab-maintenance.env"
STATE_DIR="/var/lib/vibefab-maintenance"
LOG_DIR="/var/log/vibefab-maintenance"
MARKER_FILE="${STATE_DIR}/pending-postboot.json"
RUN_LOG="${LOG_DIR}/last-maintenance.log"

mkdir -p "${STATE_DIR}" "${LOG_DIR}"
: > "${RUN_LOG}"
exec > >(tee -a "${RUN_LOG}") 2>&1

if [[ -f "${ENV_FILE}" ]]; then
    # shellcheck disable=SC1090
    source "${ENV_FILE}"
fi

HC_PING_URL="${HC_PING_URL:-}"
VIBEFAB_API_URL="${VIBEFAB_API_URL:-http://127.0.0.1:8420}"
DRAIN_TIMEOUT_SECONDS="${DRAIN_TIMEOUT_SECONDS:-14400}"
POLL_INTERVAL_SECONDS="${POLL_INTERVAL_SECONDS:-30}"
REBOOT_ALWAYS="${REBOOT_ALWAYS:-true}"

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
        curl -fsS -m 15 --retry 3 --data-raw "${body}" "${url}" >/dev/null || log "WARN: healthchecks ping failed: ${url}"
    else
        curl -fsS -m 15 --retry 3 "${url}" >/dev/null || log "WARN: healthchecks ping failed: ${url}"
    fi
}

on_error() {
    local rc=$?
    local line=$1
    log "ERROR: Weekly maintenance failed at line ${line} (exit ${rc})"
    local tail_log
    tail_log="$(tail -c 8000 "${RUN_LOG}" 2>/dev/null || true)"
    hc_ping "/fail" "Host: $(hostname)
Stage: pre-reboot maintenance (line ${line}, exit ${rc})

${tail_log}"
    exit "${rc}"
}
trap 'on_error $LINENO' ERR

START_EPOCH="$(date +%s)"
START_ISO="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
log "=== VibeFab Weekly Maintenance Started on $(hostname) (kernel $(uname -r)) ==="
hc_ping "/start" "Host: $(hostname)
Started: ${START_ISO}
Kernel: $(uname -r)
Phase: stopping VibeFab daemon and draining active work"

# 1. Stop VibeFab daemon gracefully (halts new issue pickups without killing active run)
if curl -fsS -m 10 "${VIBEFAB_API_URL}/api/overview" >/dev/null 2>&1; then
    log "Stopping VibeFab daemon via ${VIBEFAB_API_URL}/api/actions/daemon/stop ..."
    STOP_RESP="$(curl -fsS -m 15 -X POST "${VIBEFAB_API_URL}/api/actions/daemon/stop" -H "Content-Type: application/json" -d "{}")"
    log "Daemon stop response: ${STOP_RESP}"
else
    log "VibeFab UI API not reachable at ${VIBEFAB_API_URL}; continuing with drain check."
fi

# 2. Wait for any in-flight VibeFab run and sandbox containers to flush out
DRAIN_START="$(date +%s)"
while true; do
    STATUS_LINE="$(python3 - "${VIBEFAB_API_URL}" << "PY"
import json, sys, urllib.request
url = sys.argv[1].rstrip("/") + "/api/overview"
try:
    with urllib.request.urlopen(url, timeout=10) as resp:
        data = json.load(resp)
except Exception:
    print("unreachable|||")
    sys.exit(0)
rt = data.get("runtime") or {}
state = str(rt.get("worker_state") or "idle")
ar = rt.get("active_run")
issue = str(ar.get("issue_number") or "") if isinstance(ar, dict) else ""
stage = str(ar.get("current_stage") or "") if isinstance(ar, dict) else ""
daemon_running = bool((rt.get("daemon") or {}).get("running", False))
print(f"{state}|{issue}|{stage}|{daemon_running}")
PY
)"
    IFS="|" read -r WORKER_STATE ACTIVE_ISSUE ACTIVE_STAGE DAEMON_RUNNING <<< "${STATUS_LINE}"

    SANDBOX_COUNT=0
    if command -v docker >/dev/null 2>&1; then
        SANDBOX_COUNT="$(docker ps --filter "name=sf-sandbox-" -q 2>/dev/null | wc -l | tr -d " ")"
    fi

    # If daemon somehow got re-enabled during drain, stop it again
    if [[ "${DAEMON_RUNNING}" == "True" ]]; then
        log "Daemon reported running during drain; re-issuing stop..."
        curl -fsS -m 10 -X POST "${VIBEFAB_API_URL}/api/actions/daemon/stop" -H "Content-Type: application/json" -d "{}" >/dev/null 2>&1 || true
    fi

    if [[ "${WORKER_STATE}" != "running" && -z "${ACTIVE_ISSUE}" && "${SANDBOX_COUNT}" == "0" ]]; then
        DRAIN_ELAPSED="$(( $(date +%s) - DRAIN_START ))"
        log "Work flushed cleanly (worker_state=${WORKER_STATE}, sandboxes=0, drain_seconds=${DRAIN_ELAPSED})."
        break
    fi

    ELAPSED="$(( $(date +%s) - DRAIN_START ))"
    if (( ELAPSED >= DRAIN_TIMEOUT_SECONDS )); then
        log "ERROR: Drain timed out after ${ELAPSED}s (worker_state=${WORKER_STATE}, issue=#${ACTIVE_ISSUE}, stage=${ACTIVE_STAGE}, sandboxes=${SANDBOX_COUNT}). Refusing to interrupt active work."
        false
    fi

    log "Waiting for in-flight work to finish (elapsed=${ELAPSED}s/${DRAIN_TIMEOUT_SECONDS}s, state=${WORKER_STATE}, issue=#${ACTIVE_ISSUE:-none}, stage=${ACTIVE_STAGE:-none}, sandboxes=${SANDBOX_COUNT})..."
    sleep "${POLL_INTERVAL_SECONDS}"
done

# 3. Upgrade all OS packages (apt + snap)
export DEBIAN_FRONTEND=noninteractive
log "Running apt-get update..."
apt-get update

UPGRADABLE_BEFORE="$(apt list --upgradable 2>/dev/null | tail -n +2 | wc -l | tr -d " ")"
log "Packages upgradable via apt: ${UPGRADABLE_BEFORE}"

log "Running apt-get full-upgrade..."
apt-get -y \
    -o Dpkg::Options::="--force-confdef" \
    -o Dpkg::Options::="--force-confold" \
    full-upgrade

log "Running apt-get autoremove --purge and clean..."
apt-get -y autoremove --purge
apt-get clean

if command -v snap >/dev/null 2>&1; then
    log "Running snap refresh..."
    snap refresh || log "WARN: snap refresh returned non-zero (continuing)"
fi

# 4. Write post-reboot marker so postboot unit restarts daemon and sends final HC success ping
DRAIN_SECONDS="$(( $(date +%s) - DRAIN_START ))"
PRE_REBOOT_SECONDS="$(( $(date +%s) - START_EPOCH ))"
python3 - "${MARKER_FILE}" "${START_ISO}" "$(uname -r)" "${DRAIN_SECONDS}" "${PRE_REBOOT_SECONDS}" "${UPGRADABLE_BEFORE}" << "PY"
import json, sys
marker_path, started_at, old_kernel, drain_s, pre_s, upgraded = sys.argv[1:7]
payload = {
    "started_at": started_at,
    "pre_reboot_kernel": old_kernel,
    "drain_seconds": int(drain_s),
    "pre_reboot_seconds": int(pre_s),
    "apt_upgradable_count": int(upgraded),
}
with open(marker_path, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, indent=2)
PY

log "Upgrades complete (apt_upgraded=${UPGRADABLE_BEFORE}, elapsed=${PRE_REBOOT_SECONDS}s). Marker written to ${MARKER_FILE}."

if [[ "${REBOOT_ALWAYS}" == "true" || -f /var/run/reboot-required ]]; then
    log "Rebooting server now..."
    sync
    systemctl reboot
else
    log "REBOOT_ALWAYS=false and no reboot required; invoking post-boot script directly."
    exec /usr/local/sbin/vibefab-weekly-maintenance-postboot.sh
fi
