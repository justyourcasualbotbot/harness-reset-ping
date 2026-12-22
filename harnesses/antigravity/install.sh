#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

install -Dm755 "${SCRIPT_DIR}/agy_reset_ping.py" "${HOME}/scripts/agy_reset_ping.py"
install -Dm644 "${SCRIPT_DIR}/systemd/agy-reset-ping.service" "${HOME}/.config/systemd/user/agy-reset-ping.service"
install -Dm644 "${SCRIPT_DIR}/systemd/agy-reset-ping-boot.timer" "${HOME}/.config/systemd/user/agy-reset-ping-boot.timer"

echo "Installed:"
echo "  ${HOME}/scripts/agy_reset_ping.py"
echo "  ${HOME}/.config/systemd/user/agy-reset-ping.service"
echo "  ${HOME}/.config/systemd/user/agy-reset-ping-boot.timer"
echo ""
echo "Next steps (zero tokens):"
echo "  python3 ~/scripts/agy_reset_ping.py --inspect"
echo "  python3 ~/scripts/agy_reset_ping.py --dry-run --schedule"
echo ""
echo "Then enable:"
echo "  systemctl --user daemon-reload"
echo "  systemctl --user enable agy-reset-ping-boot.timer"
echo "  systemctl --user start agy-reset-ping.service"
echo "  systemctl --user enable agy-reset-ping.timer"
