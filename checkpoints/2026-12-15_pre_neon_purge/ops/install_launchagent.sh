#!/usr/bin/env bash
# Installs and activates the LaunchAgent for MCX & Stock Options Paper Desk (24/7 standby + auto-start).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
PLIST_NAME="com.titanium.mcx.paper.plist"
SRC_PLIST="${SCRIPT_DIR}/${PLIST_NAME}"
DEST_DIR="${HOME}/Library/LaunchAgents"
DEST_PLIST="${DEST_DIR}/${PLIST_NAME}"
LOG_DIR="${HOME}/Library/Logs/mcx-desk"
ERR_LOG="${LOG_DIR}/mcx_daemon_err.log"
UID_NUM="$(id -u)"

mkdir -p "${DEST_DIR}" "${LOG_DIR}"
chmod 700 "${LOG_DIR}"
chmod +x "${SCRIPT_DIR}/start_detached.sh"

echo "Validating ${SRC_PLIST}..."
plutil -lint "${SRC_PLIST}"

: > "${ERR_LOG}"

cp "${SRC_PLIST}" "${DEST_PLIST}"
plutil -lint "${DEST_PLIST}"

launchctl bootout "gui/${UID_NUM}" "${DEST_PLIST}" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "${DEST_PLIST}"

sleep 2
if grep -q "Operation not permitted" "${ERR_LOG}" 2>/dev/null; then
  REAL_PY="$(readlink -f "${PROJECT_DIR}/.venv/bin/python" 2>/dev/null || echo "/opt/homebrew/bin/python3")"
  echo ""
  echo "WARNING: macOS blocked launchd from accessing ~/Desktop ('Operation not permitted')."
  echo "Actual error:"
  cat "${ERR_LOG}"
  echo ""
  echo "Fix (1-time, 15 seconds):"
  echo "  1. Open System Settings -> Privacy & Security -> Full Disk Access"
  echo "  2. Click '+' -> press Cmd+Shift+G -> paste: ${REAL_PY} -> Open -> toggle ON"
  echo "  3. Re-run: ./ops/install_launchagent.sh"
  echo ""
  launchctl bootout "gui/${UID_NUM}" "${DEST_PLIST}" 2>/dev/null || true
  exit 1
fi

echo "Installed and loaded ${PLIST_NAME}."
echo "Mode:      24/7 standby daemon (market-active Mon-Fri 08:55-23:40/23:58 IST)."
echo "Dashboard: http://127.0.0.1:8501"
echo "Logs:      ${LOG_DIR}/mcx_daemon.log"
