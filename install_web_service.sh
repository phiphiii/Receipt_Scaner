#!/usr/bin/env bash
# Installs the receipt web page (webapp.py) as a systemd service that starts on boot.
# Run on the Raspberry Pi from any folder, as the user who runs scanner.py:
#   ./install_web_service.sh
# Afterwards: http://<RPi address>:8000   (hostname -I prints the address)
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${SUDO_USER:-$USER}"
UNIT=/etc/systemd/system/receipt-web.service

if ! python3 -c "import flask" 2>/dev/null; then
    echo "[INFO] Instalacja Flaska (python3-flask)..."
    sudo apt install -y python3-flask
fi

sed -e "s|__USER__|${RUN_USER}|g" -e "s|__DIR__|${DIR}|g" "${DIR}/receipt-web.service" | sudo tee "${UNIT}" > /dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now receipt-web.service
sudo systemctl restart receipt-web.service
echo "[INFO] Usługa receipt-web.service działa i uruchomi się po każdym starcie systemu."
echo "[INFO] Adres strony: http://$(hostname -I | awk '{print $1}'):8000"
echo "[INFO] Podgląd logów: journalctl -u receipt-web.service -f"
