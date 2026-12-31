#!/bin/bash
# Deploy sentinel-sensor to a remote host via rsync + uv.
# Usage: ./deploy.sh [user@]<target_host> [role]
# Example: ./deploy.sh proxBig.prox proxmox-node
#          ./deploy.sh root@192.168.68.202 linux-server
#          ./deploy.sh opsadmin@tj-server linux-server   # sudo login, no root ssh
#
# A user@ prefix (or SENSOR_SSH_USER) logs in as that user and runs the
# privileged steps through `sudo -n`, for hosts that refuse root ssh. Files
# still land in /opt, /etc and /var/lib owned by root either way.

set -euo pipefail

TARGET_RAW="${1:?Usage: $0 [user@]<target_host> [role]}"
TARGET="${TARGET_RAW##*@}"
SSH_USER="${SENSOR_SSH_USER:-}"
if [ -z "${SSH_USER}" ] && [ "${TARGET_RAW}" != "${TARGET}" ]; then
    SSH_USER="${TARGET_RAW%@*}"
fi
SSH_USER="${SSH_USER:-root}"
ROLE="${2:-linux-server}"
SENSOR_DIR=/opt/sentinel-sensor
CONFIG_DIR=/etc/sentinel-sensor
STATE_DIR=/var/lib/sentinel-sensor
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SSH="ssh -o StrictHostKeyChecking=accept-new"
LOGIN="${SSH_USER}@${TARGET}"
STAGE="/tmp/sentinel-sensor-stage"

# Privileged steps go through stdin, so nothing has to survive two rounds of
# shell quoting: `root_sh <<'EOF'` runs the block as root on the target.
if [ "${SSH_USER}" = "root" ]; then
    root_sh() { ${SSH} "${LOGIN}" "bash -s"; }
else
    root_sh() { ${SSH} "${LOGIN}" "sudo -n bash -s"; }
fi

echo "==> Deploying sentinel-sensor to ${LOGIN} (role: ${ROLE})"

if [ "${SSH_USER}" != "root" ]; then
    ${SSH} "${LOGIN}" "sudo -n true" ||
        { echo "ERROR: ${LOGIN} needs passwordless sudo, or deploy as root." >&2; exit 1; }
fi

# 1. Create remote directories
root_sh <<EOF
set -euo pipefail
mkdir -p ${SENSOR_DIR} ${CONFIG_DIR} ${STATE_DIR}
EOF

# 2. Sync sensor files — exclude build artifacts and local venv. rsync cannot
# sudo on the far side, so a non-root login stages in /tmp and one sudo copy
# puts the tree under /opt.
if [ "${SSH_USER}" = "root" ]; then
    SYNC_TARGET="${SENSOR_DIR}"
else
    SYNC_TARGET="${STAGE}"
    ${SSH} "${LOGIN}" "mkdir -p ${STAGE}"
fi

rsync -az --delete -e "ssh -o StrictHostKeyChecking=accept-new" \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='.venv' \
    --exclude='venv' \
    --exclude='.git' \
    --exclude='deploy.sh' \
    "${SCRIPT_DIR}/" "${LOGIN}:${SYNC_TARGET}/"

if [ "${SSH_USER}" != "root" ]; then
    root_sh <<EOF
set -euo pipefail
rsync -a --delete --exclude='.venv' ${STAGE}/ ${SENSOR_DIR}/
rm -rf ${STAGE}
EOF
fi

# 3. Install uv if not already present, then sync the venv
root_sh <<EOF
set -euo pipefail
export PATH="\$HOME/.local/bin:\$PATH"
if ! command -v uv >/dev/null 2>&1; then
    echo "==> Installing uv..."
    apt-get install -y curl --no-install-recommends -qq
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="\$HOME/.local/bin:\$PATH"
fi
cd ${SENSOR_DIR}
echo "==> Syncing Python environment with uv..."
uv sync --python 3.12
echo "==> Python environment ready."
EOF

# 4. Install config only if not already present (never overwrite existing key)
root_sh <<EOF
set -euo pipefail
if [ ! -f ${CONFIG_DIR}/config.yaml ]; then
    cp ${SENSOR_DIR}/config.yaml.template ${CONFIG_DIR}/config.yaml
    sed -i 's/role: "proxmox-node"/role: "${ROLE}"/' ${CONFIG_DIR}/config.yaml
    chmod 600 ${CONFIG_DIR}/config.yaml
    echo ""
    echo "ACTION REQUIRED: edit ${CONFIG_DIR}/config.yaml on ${TARGET}"
    echo "  Set agent_id  — unique name for this host (e.g. proxbig)"
    echo "  Set api_key   — match SENSOR_API_KEY in SentinelZero .env"
    echo "  Set host_ip   — this host IP (e.g. 172.16.0.10)"
    echo ""
else
    echo "Config exists — preserving ${CONFIG_DIR}/config.yaml"
fi
EOF

# 5. Install and enable systemd service
root_sh <<EOF
set -euo pipefail
cp ${SENSOR_DIR}/sentinel-sensor.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable sentinel-sensor
EOF

SUDO_HINT=""
[ "${SSH_USER}" = "root" ] || SUDO_HINT="sudo "

echo ""
echo "==> Deploy complete: ${LOGIN}"
echo "    Edit config : ssh ${LOGIN} ${SUDO_HINT}vi ${CONFIG_DIR}/config.yaml"
echo "    Start       : ssh ${LOGIN} ${SUDO_HINT}systemctl start sentinel-sensor"
echo "    Logs        : ssh ${LOGIN} ${SUDO_HINT}journalctl -u sentinel-sensor -f"
