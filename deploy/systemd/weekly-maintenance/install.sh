#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
    echo "Run as root: sudo $0 [HEALTHCHECKS_PING_URL]" >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HC_URL_ARG="${1:-}"
DEFAULT_USER="${SUDO_USER:-}"

install -m 0755 "${SCRIPT_DIR}/vibefab-weekly-maintenance.sh" /usr/local/sbin/vibefab-weekly-maintenance.sh
install -m 0755 "${SCRIPT_DIR}/vibefab-weekly-maintenance-postboot.sh" /usr/local/sbin/vibefab-weekly-maintenance-postboot.sh
install -m 0644 "${SCRIPT_DIR}/vibefab-weekly-maintenance.service" /etc/systemd/system/vibefab-weekly-maintenance.service
install -m 0644 "${SCRIPT_DIR}/vibefab-weekly-maintenance.timer" /etc/systemd/system/vibefab-weekly-maintenance.timer
install -m 0644 "${SCRIPT_DIR}/vibefab-weekly-maintenance-postboot.service" /etc/systemd/system/vibefab-weekly-maintenance-postboot.service

mkdir -p /var/lib/vibefab-maintenance /var/log/vibefab-maintenance

if [[ -f "${SCRIPT_DIR}/vibefab-maintenance.env" ]]; then
    install -m 0600 "${SCRIPT_DIR}/vibefab-maintenance.env" /etc/vibefab-maintenance.env
elif [[ ! -f /etc/vibefab-maintenance.env ]]; then
    install -m 0600 "${SCRIPT_DIR}/vibefab-maintenance.env.example" /etc/vibefab-maintenance.env
fi

if [[ -n "${DEFAULT_USER}" ]] && grep -q 'VIBEFAB_USER="REPLACE_WITH_USER"' /etc/vibefab-maintenance.env; then
    python3 - "${DEFAULT_USER}" << "PY"
import pathlib, re, sys
user = sys.argv[1].strip()
p = pathlib.Path("/etc/vibefab-maintenance.env")
txt = p.read_text(encoding="utf-8")
txt = re.sub(r'^VIBEFAB_USER="REPLACE_WITH_USER"$', f'VIBEFAB_USER="{user}"', txt, flags=re.M)
p.write_text(txt, encoding="utf-8")
PY
    chmod 0600 /etc/vibefab-maintenance.env
    echo "Set VIBEFAB_USER=\"${DEFAULT_USER}\" in /etc/vibefab-maintenance.env"
fi

if [[ -n "${HC_URL_ARG}" ]]; then
    python3 - "${HC_URL_ARG}" << "PY"
import pathlib, re, sys
url = sys.argv[1].strip()
p = pathlib.Path("/etc/vibefab-maintenance.env")
txt = p.read_text(encoding="utf-8")
if re.search(r"^HC_PING_URL=", txt, flags=re.M):
    txt = re.sub(r"^HC_PING_URL=.*$", "HC_PING_URL=\"" + url + "\"", txt, flags=re.M)
else:
    txt += "\nHC_PING_URL=\"" + url + "\"\n"
p.write_text(txt, encoding="utf-8")
PY
    chmod 0600 /etc/vibefab-maintenance.env
    echo "Updated HC_PING_URL in /etc/vibefab-maintenance.env"
fi

systemctl daemon-reload
systemd-analyze verify \
    /etc/systemd/system/vibefab-weekly-maintenance.service \
    /etc/systemd/system/vibefab-weekly-maintenance.timer \
    /etc/systemd/system/vibefab-weekly-maintenance-postboot.service

systemctl enable --now vibefab-weekly-maintenance.timer
systemctl enable vibefab-weekly-maintenance-postboot.service

echo ""
echo "=== Installed & Enabled ==="
systemctl list-timers vibefab-weekly-maintenance.timer --no-pager
echo ""
if grep -q "REPLACE_WITH_UUID" /etc/vibefab-maintenance.env; then
    echo "NEXT STEP: Edit /etc/vibefab-maintenance.env (or re-run: sudo $0 https://hc-ping.com/<YOUR-UUID>)"
fi
if grep -q "REPLACE_WITH_USER" /etc/vibefab-maintenance.env; then
    echo "NEXT STEP: Set VIBEFAB_USER in /etc/vibefab-maintenance.env to the Linux user running vibefab-ui.service"
fi
