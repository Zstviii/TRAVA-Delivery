#!/usr/bin/env bash
set -Eeuo pipefail

readonly HEADSCALE_VERSION="0.29.8"
readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly HEADSCALE_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
readonly CONFIG_PATH="/etc/headscale/config.yaml"
readonly POLICY_PATH="/etc/headscale/policy.hujson"

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

if [[ "$EUID" -ne 0 ]]; then
    fail "Run this installer with sudo."
fi

if [[ ! -r /etc/os-release ]]; then
    fail "Cannot identify the operating system."
fi
# shellcheck disable=SC1091
source /etc/os-release
[[ "${ID:-}" == "ubuntu" ]] || fail "Ubuntu Server is required."

python3 - "${VERSION_ID:-0}" <<'PY'
import sys

try:
    version = tuple(int(part) for part in sys.argv[1].split(".")[:2])
except ValueError:
    raise SystemExit("Cannot parse Ubuntu version.")
if version < (22, 4):
    raise SystemExit("Ubuntu Server 22.04 or newer is required.")
PY

if dpkg-query -W -f='${db:Status-Status}' headscale 2>/dev/null | grep -qx installed; then
    fail "Headscale is already installed. Use upgrade-headscale.sh; do not overwrite existing state."
fi
if [[ -e "$CONFIG_PATH" || -e "$POLICY_PATH" || -e /var/lib/headscale ]]; then
    fail "Existing Headscale configuration or state found. Back it up and inspect it before proceeding."
fi

read -r -p "Headscale public FQDN (DNS already points to this VPS): " HEADSCALE_FQDN
read -r -p "Administrator email for Let's Encrypt: " ACME_EMAIL
read -r -p "Headscale administrator username [trava-admin]: " ADMIN_USER
ADMIN_USER="${ADMIN_USER:-trava-admin}"
read -r -p "VPS public IPv4 for embedded DERP (optional): " VPS_IPV4

python3 - "$HEADSCALE_FQDN" "$ACME_EMAIL" "$ADMIN_USER" "$VPS_IPV4" <<'PY'
import ipaddress
import re
import sys

fqdn, email, username, ipv4 = sys.argv[1:]
label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
if not re.fullmatch(rf"{label}(?:\.{label})+", fqdn):
    raise SystemExit("Enter a valid public DNS name (without scheme or trailing dot).")
if fqdn.rsplit(".", 1)[-1].lower() in {"internal", "invalid", "local", "localhost"}:
    raise SystemExit("Headscale requires a real public DNS name for HTTPS/ACME.")
if not re.fullmatch(r"[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+", email):
    raise SystemExit("Enter a valid administrator email address.")
if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}", username):
    raise SystemExit("Username must contain 1-32 letters, digits, '_' or '-'.")
if ipv4:
    try:
        address = ipaddress.IPv4Address(ipv4)
    except ipaddress.AddressValueError:
        raise SystemExit("The optional DERP address must be a public IPv4 address.")
    if not address.is_global:
        raise SystemExit("Use the real public IPv4 address or leave it empty.")
PY

read -r -p "Confirm DNS and VPS firewall are ready; type YES to continue: " CONFIRM
[[ "$CONFIRM" == "YES" ]] || fail "Installation cancelled."

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates curl

ARCH="$(dpkg --print-architecture)"
case "$ARCH" in
    amd64|arm64) ;;
    *) fail "No verified Headscale DEB architecture is configured for: $ARCH" ;;
esac

PACKAGE="headscale_${HEADSCALE_VERSION}_linux_${ARCH}.deb"
RELEASE_URL="https://github.com/juanfont/headscale/releases/download/v${HEADSCALE_VERSION}"
WORK_DIR="$(mktemp -d)"
cleanup() {
    rm -f -- "$WORK_DIR/$PACKAGE" "$WORK_DIR/checksums.txt"
    rmdir -- "$WORK_DIR"
}
trap cleanup EXIT

curl --fail --silent --show-error --location \
    "$RELEASE_URL/$PACKAGE" --output "$WORK_DIR/$PACKAGE"
curl --fail --silent --show-error --location \
    "$RELEASE_URL/checksums.txt" --output "$WORK_DIR/checksums.txt"
grep -F "  $PACKAGE" "$WORK_DIR/checksums.txt" >/dev/null \
    || fail "Official checksum for $PACKAGE is missing."
(cd "$WORK_DIR" && grep -F "  $PACKAGE" checksums.txt | sha256sum --check)

install -d -o root -g root -m 0700 /var/cache/headscale
install -o root -g root -m 0600 "$WORK_DIR/$PACKAGE" "/var/cache/headscale/$PACKAGE"
DEBIAN_FRONTEND=noninteractive apt-get install -y "/var/cache/headscale/$PACKAGE"

systemctl stop headscale
getent group headscale >/dev/null || fail "The official package did not create the headscale group."
id headscale >/dev/null 2>&1 || fail "The official package did not create the headscale service user."
install -o root -g headscale -m 0640 \
    "$HEADSCALE_DIR/config.yaml.example" "$CONFIG_PATH"

python3 - "$CONFIG_PATH" "$HEADSCALE_FQDN" "$ACME_EMAIL" "$VPS_IPV4" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
fqdn, email, ipv4 = sys.argv[2:]
content = path.read_text(encoding="utf-8")
replacements = (
    ("server_url: https://HEADSCALE_PUBLIC_FQDN_REQUIRED", f"server_url: https://{fqdn}"),
    ("acme_email: ADMIN_EMAIL_REQUIRED", f"acme_email: {email}"),
    ("tls_letsencrypt_hostname: HEADSCALE_PUBLIC_FQDN_REQUIRED", f"tls_letsencrypt_hostname: {fqdn}"),
)
for old, new in replacements:
    if content.count(old) != 1:
        raise SystemExit(f"Expected exactly one config marker: {old}")
    content = content.replace(old, new)
if ipv4:
    old = "    # ipv4: PUBLIC_VPS_IPV4_REQUIRED"
    if content.count(old) != 1:
        raise SystemExit("Expected exactly one optional DERP IPv4 marker.")
    content = content.replace(old, f"    ipv4: {ipv4}")
path.write_text(content, encoding="utf-8")
PY
chown root:headscale "$CONFIG_PATH"
chmod 0640 "$CONFIG_PATH"

# The configured policy path must exist for configtest.
printf '{ "grants": [] }\n' > "$POLICY_PATH"
chown root:headscale "$POLICY_PATH"
chmod 0640 "$POLICY_PATH"
runuser -u headscale -- headscale configtest -c "$CONFIG_PATH"
systemctl enable headscale
systemctl restart headscale
systemctl is-active --quiet headscale || fail "Headscale did not start; inspect journalctl -u headscale."

headscale users create "$ADMIN_USER"
python3 - "$POLICY_PATH" "$HEADSCALE_DIR/policy.hujson.example" "$ADMIN_USER" <<'PY'
from pathlib import Path
import sys

destination = Path(sys.argv[1])
template = Path(sys.argv[2])
username = sys.argv[3]
content = template.read_text(encoding="utf-8")
if content.count("trava-admin@") != 1:
    raise SystemExit("Expected exactly one Headscale admin marker in policy template.")
destination.write_text(
    content.replace("trava-admin@", f"{username}@"),
    encoding="utf-8",
)
PY
chown root:headscale "$POLICY_PATH"
chmod 0640 "$POLICY_PATH"

if ! headscale policy check --file "$POLICY_PATH"; then
    printf '{ "grants": [] }\n' > "$POLICY_PATH"
    chown root:headscale "$POLICY_PATH"
    chmod 0640 "$POLICY_PATH"
    if ! systemctl reload headscale; then
        printf 'ERROR: failed to reload the deny-all fallback policy.\n' >&2
    fi
    fail "Policy validation failed; deny-all policy was restored."
fi
systemctl reload headscale

install -o root -g root -m 0755 \
    "$SCRIPT_DIR/healthcheck.sh" /usr/local/sbin/trava-headscale-healthcheck
install -o root -g root -m 0755 \
    "$SCRIPT_DIR/backup-headscale.sh" /usr/local/sbin/backup-headscale.sh
install -o root -g root -m 0755 \
    "$SCRIPT_DIR/upgrade-headscale.sh" /usr/local/sbin/upgrade-headscale.sh

/usr/local/sbin/trava-headscale-healthcheck
printf 'Headscale %s is installed and enabled. Add individual staff usernames to group:trava-staff before issuing access.\n' \
    "$HEADSCALE_VERSION"
