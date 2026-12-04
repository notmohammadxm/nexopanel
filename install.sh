#!/usr/bin/env bash
set -Eeuo pipefail

REPO="https://github.com/notmohammadxm/nexopanel"
APP_DIR="/opt/nexopanel"
ETC_DIR="/etc/nexopanel"
DATA_DIR="/var/lib/nexopanel"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

say(){ printf '\n\033[1;36m[NEXO]\033[0m %s\n' "$*"; }
die(){ printf '\n\033[1;31m[ERROR]\033[0m %s\n' "$*" >&2; exit 1; }

[[ "$(id -u)" -eq 0 ]] || die "Run as root: curl ... | sudo bash"
[[ -r /etc/os-release ]] || die "Cannot identify operating system."
# shellcheck disable=SC1091
. /etc/os-release
[[ "$ID" == "ubuntu" && "$VERSION_ID" == "26.04" ]] || die "NexoPanel installer currently supports Ubuntu Server 26.04 LTS only."

REINSTALL="$(printenv NEXO_REINSTALL || printf '0')"
if [[ -f "$ETC_DIR/config.json" && "$REINSTALL" != "1" ]]; then
  die "An existing installation was found. This installer will not overwrite its database/config. Set NEXO_REINSTALL=1 only if you intend to reinitialize it."
fi

say "Installing system packages..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends ca-certificates curl jq unzip openssl python3

ARCH="$(dpkg --print-architecture)"
case "$ARCH" in
  amd64) XRAY_ASSET="Xray-linux-64.zip" ;;
  arm64) XRAY_ASSET="Xray-linux-arm64-v8a.zip" ;;
  *) die "Unsupported architecture: $ARCH (supported: amd64, arm64)." ;;
esac

say "Downloading NexoPanel from GitHub..."
curl -fsSL "$REPO/archive/refs/heads/main.tar.gz" -o "$TMP_DIR/nexo.tar.gz"
mkdir -p "$TMP_DIR/source"
tar -xzf "$TMP_DIR/nexo.tar.gz" --strip-components=1 -C "$TMP_DIR/source"
[[ -f "$TMP_DIR/source/app.py" && -f "$TMP_DIR/source/web/index.html" ]] || die "Repository archive does not contain the expected NexoPanel files."
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR"
cp -a "$TMP_DIR/source/." "$APP_DIR/"

say "Downloading the latest official Xray-core release..."
RELEASE_JSON="$(curl -fsSL https://api.github.com/repos/XTLS/Xray-core/releases/latest)"
XRAY_URL="$(jq -r --arg name "$XRAY_ASSET" '.assets[] | select(.name==$name) | .browser_download_url' <<<"$RELEASE_JSON" | head -n1)"
XRAY_SHA="$(jq -r --arg name "$XRAY_ASSET" '.assets[] | select(.name==$name) | .digest // empty' <<<"$RELEASE_JSON" | head -n1 | sed 's/^sha256://')"
[[ -n "$XRAY_URL" ]] || die "Could not find Xray asset $XRAY_ASSET in the latest release."
curl -fL --retry 3 "$XRAY_URL" -o "$TMP_DIR/xray.zip"
if [[ -n "$XRAY_SHA" ]]; then
  echo "$XRAY_SHA  $TMP_DIR/xray.zip" | sha256sum -c - >/dev/null || die "Xray archive checksum verification failed."
fi
unzip -oq "$TMP_DIR/xray.zip" xray -d "$TMP_DIR/xray"
install -m 0755 "$TMP_DIR/xray/xray" /usr/local/bin/xray
XRAY_VERSION="$(/usr/local/bin/xray version | head -n1 | tr -d '\r')"
say "Installed $XRAY_VERSION"

say "Preparing the local panel account and directories..."
if ! id nexopanel >/dev/null 2>&1; then
  useradd --system --home-dir "$DATA_DIR" --create-home --shell /usr/sbin/nologin nexopanel
fi
install -d -o root -g nexopanel -m 2750 "$ETC_DIR"
install -d -o root -g root -m 0700 "$DATA_DIR"
install -d -o root -g root -m 0755 "$APP_DIR"

PUBLIC_IP="$(printenv NEXO_SERVER_IP || true)"
if [[ -z "$PUBLIC_IP" ]]; then
  PUBLIC_IP="$(curl -4fsS --max-time 5 https://api.ipify.org 2>/dev/null || true)"
fi
if [[ -t 0 ]]; then
  printf 'Detected public IPv4: %s\n' "$PUBLIC_IP"
  read -r -p "Server public IP (IPv4/IPv6): " INPUT_IP
  [[ -n "$INPUT_IP" ]] && PUBLIC_IP="$INPUT_IP"
fi
[[ -n "$PUBLIC_IP" ]] || die "Public IP could not be detected. Re-run with NEXO_SERVER_IP=<your-public-IP>."
python3 - "$PUBLIC_IP" <<'PY' || die "Invalid IP address."
import ipaddress,sys
ipaddress.ip_address(sys.argv[1])
PY

ADMIN_PASSWORD="$(printenv NEXO_ADMIN_PASSWORD || true)"
if [[ -z "$ADMIN_PASSWORD" ]]; then
  if [[ -t 0 ]]; then
    read -r -s -p "Choose panel admin password (minimum 12 characters): " ADMIN_PASSWORD
    printf '\n'
    read -r -s -p "Confirm admin password: " ADMIN_PASSWORD_CONFIRM
    printf '\n'
    [[ "$ADMIN_PASSWORD" == "$ADMIN_PASSWORD_CONFIRM" ]] || die "Passwords do not match."
  else
    die "Set NEXO_ADMIN_PASSWORD before running this installer non-interactively."
  fi
fi
PASS_LEN="$(printf '%s' "$ADMIN_PASSWORD" | wc -c)"
[[ "$PASS_LEN" -ge 12 ]] || die "Admin password must contain at least 12 characters."
umask 077
printf '%s\n' "$ADMIN_PASSWORD" > "$ETC_DIR/bootstrap-password"
unset ADMIN_PASSWORD ADMIN_PASSWORD_CONFIRM 2>/dev/null || true

KEY_OUTPUT="$(/usr/local/bin/xray x25519 2>&1)"
PRIVATE_KEY="$(awk -F': ' '/^PrivateKey:|^Private key:/ {print $2; exit}' <<<"$KEY_OUTPUT")"
PUBLIC_KEY="$(awk -F': ' '/^Password:|^Password \(PublicKey\):|^Public key:/ {print $2; exit}' <<<"$KEY_OUTPUT")"
if [[ -z "$PUBLIC_KEY" && -n "$PRIVATE_KEY" ]]; then
  DERIVE_OUTPUT="$(/usr/local/bin/xray x25519 -i "$PRIVATE_KEY" 2>&1)"
  PUBLIC_KEY="$(awk -F': ' '/^Password:|^Password \(PublicKey\):|^Public key:/ {print $2; exit}' <<<"$DERIVE_OUTPUT")"
fi
[[ -n "$PRIVATE_KEY" && -n "$PUBLIC_KEY" ]] || die "Could not generate the Xray REALITY key pair. Output: $KEY_OUTPUT"
SHORT_ID="$(openssl rand -hex 8)"

# Use a loopback-only TLS target. Unauthenticated scans are not forwarded to a public
# third-party host, avoiding an accidental open TCP relay on the VPN port.
say "Creating a loopback-only REALITY fallback target..."
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
  -keyout "$ETC_DIR/fallback.key" -out "$ETC_DIR/fallback.crt" -days 3650 \
  -subj "/CN=localhost" -addext "subjectAltName=IP:127.0.0.1,DNS:localhost" >/dev/null 2>&1
chmod 0640 "$ETC_DIR/fallback.key"
chmod 0644 "$ETC_DIR/fallback.crt"
chown root:nexopanel "$ETC_DIR/fallback.key" "$ETC_DIR/fallback.crt"

say "Writing systemd services..."
install -m 0644 "$APP_DIR/systemd/nexo-fallback.service" /etc/systemd/system/nexo-fallback.service
install -m 0644 "$APP_DIR/systemd/xray-nexo.service" /etc/systemd/system/xray-nexo.service
install -m 0644 "$APP_DIR/systemd/nexopanel.service" /etc/systemd/system/nexopanel.service

say "Generating configuration..."
python3 "$APP_DIR/app.py" init \
  --password-file "$ETC_DIR/bootstrap-password" \
  --server-ip "$PUBLIC_IP" \
  --private-key "$PRIVATE_KEY" \
  --public-key "$PUBLIC_KEY" \
  --short-id "$SHORT_ID" \
  --reality-dest "127.0.0.1:9443"
chown root:nexopanel "$ETC_DIR/xray.json"
chmod 0640 "$ETC_DIR/xray.json"
chown root:root "$ETC_DIR/config.json"
chmod 0600 "$ETC_DIR/config.json"
unset PRIVATE_KEY PUBLIC_KEY KEY_OUTPUT

say "Starting services..."
systemctl daemon-reload
systemctl enable --now nexo-fallback.service
systemctl enable --now xray-nexo.service
systemctl enable --now nexopanel.service

if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
  ufw allow 443/tcp >/dev/null || true
fi

say "Installation completed."
printf '\n'
printf '  VPN endpoint : %s:443/tcp (VLESS / REALITY / Vision)\n' "$PUBLIC_IP"
printf '  Panel bind   : 127.0.0.1:8787 (not public)\n'
printf '  Xray         : %s\n' "$XRAY_VERSION"
printf '\n'
printf 'Open an SSH tunnel from your computer:\n'
printf '  ssh -L 8787:127.0.0.1:8787 <SSH_USER>@%s\n' "$PUBLIC_IP"
printf 'Then open: http://127.0.0.1:8787\n'
printf '\n'
printf 'The admin password was entered during install. Store it in a password manager.\n'
printf 'Allow TCP 443 in your VPS provider firewall if it is enabled.\n'
printf 'Note: subscription exports are static Base64 snapshots in IP-only mode; see README for the one-port limitation.\n'
