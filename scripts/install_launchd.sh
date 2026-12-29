#!/usr/bin/env bash
# Install cmcc-benefits Web console as a 24/7 macOS launchd user service (LaunchAgent).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WEB_SCRIPT="${SCRIPT_DIR}/cmcc_web.py"
PYTHON_BIN="${CMCC_PYTHON_BIN:-$(command -v python3)}"
HOST="${CMCC_WEB_HOST:-127.0.0.1}"
PORT="${CMCC_WEB_PORT:-18787}"
LABEL="com.cmcc-benefits.web"
PLIST_DIR="${HOME}/Library/LaunchAgents"
PLIST_PATH="${PLIST_DIR}/${LABEL}.plist"
LOG_DIR="${HOME}/.local/share/cmcc-benefits"
UID_NUM="$(id -u)"

mkdir -p "${PLIST_DIR}" "${LOG_DIR}"

cat > "${PLIST_PATH}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>${WEB_SCRIPT}</string>
    <string>--host</string>
    <string>${HOST}</string>
    <string>--port</string>
    <string>${PORT}</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/web.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/web.stderr.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/${UID_NUM}" "${PLIST_PATH}" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "${PLIST_PATH}"
launchctl kickstart -k "gui/${UID_NUM}/${LABEL}"

echo "Installed and started ${LABEL} -> http://${HOST}:${PORT}"
echo "Plist: ${PLIST_PATH}"
echo "Logs:  ${LOG_DIR}/web.stdout.log"
