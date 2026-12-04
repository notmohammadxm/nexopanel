#!/usr/bin/env bash
set -Eeuo pipefail

[[ "$(id -u)" -eq 0 ]] || { echo "Run as root." >&2; exit 1; }
[[ -f /etc/nexopanel/config.json ]] || { echo "NexoPanel is not installed." >&2; exit 1; }

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
REPO="https://github.com/notmohammadxm/nexopanel"

echo "[NEXO] Downloading latest panel code..."
curl -fsSL "$REPO/archive/refs/heads/main.tar.gz" -o "$TMP_DIR/source.tar.gz"
mkdir -p "$TMP_DIR/source"
tar -xzf "$TMP_DIR/source.tar.gz" --strip-components=1 -C "$TMP_DIR/source"

[[ -s "$TMP_DIR/source/app.py" && -s "$TMP_DIR/source/web/index.html" ]] || {
  echo "Invalid repository archive." >&2
  exit 1
}

install -m 0755 "$TMP_DIR/source/app.py" /opt/nexopanel/app.py
install -d -m 0755 /opt/nexopanel/web
install -m 0644 "$TMP_DIR/source/web/index.html" /opt/nexopanel/web/index.html
python3 -m py_compile /opt/nexopanel/app.py
systemctl restart nexopanel.service
echo "[NEXO] Panel code updated. Database and /etc/nexopanel configuration were preserved."
