#!/usr/bin/env bash
# One-time setup of automatic code updates on the Raspberry Pi.
# Run inside the git clone (e.g. ~/receipt_scanner), as the normal user:
#   bash RPI_Code/install_autoupdate.sh
# It sets the GitHub remote, installs the web page service (install_web_service.sh)
# and a systemd timer that runs update_from_github.sh every few minutes.
set -euo pipefail

CODE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "${CODE_DIR}")"
REPO_URL="git@github.com:phiphiii/Receipt_Scanner.git"   # private repo, read via deploy key
BRANCH="main"
INTERVAL="5min"                                          # how often GitHub is checked

cd "${REPO_DIR}"
if git remote get-url origin > /dev/null 2>&1; then
    git remote set-url origin "${REPO_URL}"
else
    git remote add origin "${REPO_URL}"
fi
git config remote.origin.fetch "+refs/heads/${BRANCH}:refs/remotes/origin/${BRANCH}"
git fetch --quiet --depth 1 origin "${BRANCH}"
git branch --quiet --set-upstream-to="origin/${BRANCH}" "${BRANCH}" 2>/dev/null || true
chmod +x "${CODE_DIR}"/*.sh

bash "${CODE_DIR}/install_web_service.sh"

sudo tee /etc/systemd/system/receipt-update.service > /dev/null <<UNIT
[Unit]
Description=Skaner paragonow - pobranie nowego kodu z GitHuba
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/bash ${CODE_DIR}/update_from_github.sh
UNIT

sudo tee /etc/systemd/system/receipt-update.timer > /dev/null <<UNIT
[Unit]
Description=Skaner paragonow - sprawdzanie GitHuba co ${INTERVAL}

[Timer]
OnBootSec=2min
OnUnitActiveSec=${INTERVAL}

[Install]
WantedBy=timers.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable --now receipt-update.timer
echo "[INFO] Automatyczna aktualizacja włączona (co ${INTERVAL}, gałąź ${BRANCH})."
echo "[INFO] Logi aktualizacji: journalctl -u receipt-update.service"
echo "[INFO] Aktualizacja od razu: sudo systemctl start receipt-update.service"
