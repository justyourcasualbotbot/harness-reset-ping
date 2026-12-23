#!/usr/bin/env bash
set -euo pipefail

FORCE=0
for arg in "$@"; do
  case "$arg" in
    --force|-f)
      FORCE=1
      ;;
    --help|-h)
      cat <<'EOF'
Usage: install.sh [--force]

Installs agy_reset_ping.py to ~/scripts/ and systemd user units to
~/.config/systemd/user/. Existing systemd unit files are preserved by default
so upgrades do not overwrite custom flags; pass --force to replace them.
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $arg (use --help for usage)" >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SYSTEMD_DIR="${HOME}/.config/systemd/user"
SERVICE_DST="${SYSTEMD_DIR}/agy-reset-ping.service"
BOOT_TIMER_DST="${SYSTEMD_DIR}/agy-reset-ping-boot.timer"

install -Dm755 "${SCRIPT_DIR}/agy_reset_ping.py" "${HOME}/scripts/agy_reset_ping.py"
echo "Installed: ${HOME}/scripts/agy_reset_ping.py"

install_unit() {
  local src="$1"
  local dst="$2"
  if [[ -e "$dst" && "$FORCE" -ne 1 ]]; then
    echo "Preserved existing unit (use --force to overwrite): ${dst}"
  else
    install -Dm644 "$src" "$dst"
    echo "Installed: ${dst}"
  fi
}

install_unit "${SCRIPT_DIR}/systemd/agy-reset-ping.service" "${SERVICE_DST}"
install_unit "${SCRIPT_DIR}/systemd/agy-reset-ping-boot.timer" "${BOOT_TIMER_DST}"

echo ""
echo "Next steps (zero tokens):"
echo "  python3 ~/scripts/agy_reset_ping.py --inspect"
echo "  python3 ~/scripts/agy_reset_ping.py --dry-run --schedule"
echo ""
echo "Then enable:"
echo "  systemctl --user daemon-reload"
echo "  systemctl --user enable agy-reset-ping-boot.timer"
echo "  # WARNING: Starting the service immediately sends a real minimal ping if"
echo "  # --dry-run shows the bucket is currently reset. Only run start now if"
echo "  # your weekly timer is already active (or you intentionally want to ping):"
echo "  systemctl --user start agy-reset-ping.service"
echo "  systemctl --user enable agy-reset-ping.timer"
