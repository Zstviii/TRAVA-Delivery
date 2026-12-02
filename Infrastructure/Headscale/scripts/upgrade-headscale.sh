#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

readonly CACHE_DIR="/var/cache/headscale"
readonly CONFIG_PATH="/etc/headscale/config.yaml"
readonly POLICY_PATH="/etc/headscale/policy.hujson"
readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

if [[ "$EUID" -ne 0 ]]; then
    fail "Run this updater with sudo."
fi
[[ "$#" -eq 1 ]] || fail "Usage: sudo upgrade-headscale.sh <target-version>"
TARGET_VERSION="$1"
[[ "$TARGET_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
    || fail "Use an explicit stable version such as 0.29.8."
dpkg-query -W -f='${db:Status-Status}' headscale 2>/dev/null | grep -qx installed \
    || fail "Headscale is not installed."
CURRENT_VERSION="$(dpkg-query -W -f='${Version}' headscale)"
dpkg --compare-versions "$TARGET_VERSION" gt "$CURRENT_VERSION" \
    || fail "Target must be newer than installed version $CURRENT_VERSION."
systemctl is-active --quiet headscale || fail "Headscale must be active before upgrade."

ARCH="$(dpkg --print-architecture)"
case "$ARCH" in
    amd64|arm64) ;;
    *) fail "No verified Headscale DEB architecture is configured for: $ARCH" ;;
esac
install -d -o root -g root -m 0700 "$CACHE_DIR"

WORK_DIR="$(mktemp -d)"
cleanup() {
    rm -f -- "$WORK_DIR"/*.deb "$WORK_DIR/checksums.txt"
    rmdir -- "$WORK_DIR"
}
trap cleanup EXIT

download_verified_package() {
    local version="$1"
    local package="headscale_${version}_linux_${ARCH}.deb"
    local release_url="https://github.com/juanfont/headscale/releases/download/v${version}"

    curl --fail --silent --show-error --location \
        "$release_url/$package" --output "$WORK_DIR/$package"
    curl --fail --silent --show-error --location \
        "$release_url/checksums.txt" --output "$WORK_DIR/checksums.txt"
    grep -F "  $package" "$WORK_DIR/checksums.txt" >/dev/null \
        || fail "Official checksum for $package is missing."
    (cd "$WORK_DIR" && grep -F "  $package" checksums.txt | sha256sum --check)
    install -o root -g root -m 0600 \
        "$WORK_DIR/$package" "$CACHE_DIR/$package"
    rm -f -- "$WORK_DIR/$package" "$WORK_DIR/checksums.txt"
}

download_verified_package "$CURRENT_VERSION"
download_verified_package "$TARGET_VERSION"
OLD_PACKAGE="$CACHE_DIR/headscale_${CURRENT_VERSION}_linux_${ARCH}.deb"
NEW_PACKAGE="$CACHE_DIR/headscale_${TARGET_VERSION}_linux_${ARCH}.deb"
BACKUP_ARCHIVE="$("$SCRIPT_DIR/backup-headscale.sh")"

rollback() {
    local reason="$1"
    printf 'Upgrade failed (%s); restoring package and database backup.\n' "$reason" >&2
    if ! systemctl stop headscale; then
        printf 'ERROR: could not stop Headscale; refusing to restore files under a running service.\n' >&2
        return 1
    fi
    if ! tar -xzf "$BACKUP_ARCHIVE" -C /; then
        printf 'ERROR: restore failed. Preserve %s and recover manually.\n' "$BACKUP_ARCHIVE" >&2
        return 1
    fi
    if ! DEBIAN_FRONTEND=noninteractive apt-get install -y --allow-downgrades \
        --no-install-recommends "$OLD_PACKAGE"; then
        printf 'ERROR: package rollback failed; backup is at %s\n' "$BACKUP_ARCHIVE" >&2
        return 1
    fi
    systemctl daemon-reload || return 1
    systemctl start headscale || return 1
    "$SCRIPT_DIR/healthcheck.sh" || {
        printf 'ERROR: rollback service check failed; backup is at %s\n' "$BACKUP_ARCHIVE" >&2
        return 1
    }
    printf 'Rollback completed. Backup retained at %s\n' "$BACKUP_ARCHIVE" >&2
    return 0
}

if ! DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "$NEW_PACKAGE"; then
    rollback "package install" \
        || fail "Automatic rollback failed; preserve backup at $BACKUP_ARCHIVE for manual recovery."
    fail "Upgrade failed; rollback completed."
fi
if ! systemctl stop headscale; then
    rollback "service stop" \
        || fail "Automatic rollback failed; preserve backup at $BACKUP_ARCHIVE for manual recovery."
    fail "Upgrade failed; rollback completed."
fi
if ! runuser -u headscale -- headscale configtest -c "$CONFIG_PATH"; then
    rollback "configtest" \
        || fail "Automatic rollback failed; preserve backup at $BACKUP_ARCHIVE for manual recovery."
    fail "Upgrade failed; rollback completed."
fi
if ! systemctl restart headscale; then
    rollback "service restart" \
        || fail "Automatic rollback failed; preserve backup at $BACKUP_ARCHIVE for manual recovery."
    fail "Upgrade failed; rollback completed."
fi
if ! headscale policy check --file "$POLICY_PATH"; then
    rollback "ACL policy validation" \
        || fail "Automatic rollback failed; preserve backup at $BACKUP_ARCHIVE for manual recovery."
    fail "Upgrade failed; rollback completed."
fi
if ! "$SCRIPT_DIR/healthcheck.sh"; then
    rollback "health check" \
        || fail "Automatic rollback failed; preserve backup at $BACKUP_ARCHIVE for manual recovery."
    fail "Upgrade failed; rollback completed."
fi

printf 'Headscale upgraded from %s to %s. Backup retained at %s\n' \
    "$CURRENT_VERSION" "$TARGET_VERSION" "$BACKUP_ARCHIVE"
