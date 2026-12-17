#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${SCRIPT_DIR}/.venv"
BIN_DIR="${HOME}/.local/bin"
CONFIG_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/gmessages-nye-drip"
DATA_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/gmessages-nye-drip"

echo "==> Creating Python virtual environment at ${VENV_DIR}"
if [ ! -d "${VENV_DIR}" ]; then
    python3 -m venv "${VENV_DIR}"
fi

echo "==> Installing Python dependencies (playwright)"
"${VENV_DIR}/bin/pip" install --upgrade pip >/dev/null
"${VENV_DIR}/bin/pip" install -r "${SCRIPT_DIR}/requirements.txt"

if [ -x /opt/google/chrome/google-chrome ] || command -v google-chrome >/dev/null 2>&1 || command -v google-chrome-stable >/dev/null 2>&1; then
    echo "==> Detected system Google Chrome (will use channel='chrome' with persistent profile)."
else
    echo "==> System Google Chrome not found; installing Playwright Chromium..."
    "${VENV_DIR}/bin/playwright" install chromium
fi

echo "==> Initializing private user directories (mode 0700)"
mkdir -p -m 0700 "${CONFIG_DIR}" "${DATA_DIR}"
chmod 0700 "${CONFIG_DIR}" "${DATA_DIR}"

if [ ! -f "${CONFIG_DIR}/templates.json" ]; then
    cp "${SCRIPT_DIR}/templates.default.json" "${CONFIG_DIR}/templates.json"
    chmod 0600 "${CONFIG_DIR}/templates.json"
    echo "==> Installed default templates to ${CONFIG_DIR}/templates.json"
fi

echo "==> Installing CLI wrapper to ${BIN_DIR}/gmessages-nye-drip"
mkdir -p "${BIN_DIR}"
cat > "${BIN_DIR}/gmessages-nye-drip" <<EOF
#!/usr/bin/env bash
exec "${VENV_DIR}/bin/python3" "${SCRIPT_DIR}/gmessages_nye_drip.py" "\$@"
EOF
chmod 0755 "${BIN_DIR}/gmessages-nye-drip"
chmod 0755 "${SCRIPT_DIR}/gmessages_nye_drip.py"

echo ""
echo "Installation complete! Run:"
echo "  gmessages-nye-drip --help"
