#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

readonly BACKUP_DIR="/var/backups/headscale"
readonly CONFIG_DIR="/etc/headscale"
readonly DATA_DIR="/var/lib/headscale"

if [[ "$EUID" -ne 0 ]]; then
    printf 'Run with sudo: sudo %s\n' "$0" >&2
    exit 1
fi
[[ -d "$CONFIG_DIR" && -s "$DATA_DIR/db.sqlite" ]] \
    || { printf 'Headscale config or SQLite database is missing.\n' >&2; exit 1; }
[[ ! -L "$BACKUP_DIR" ]] \
    || { printf 'Refusing to use a symlink as the backup directory.\n' >&2; exit 1; }

install -d -o root -g root -m 0700 "$BACKUP_DIR"
chown root:root "$BACKUP_DIR"
chmod 0700 "$BACKUP_DIR"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
ARCHIVE="$BACKUP_DIR/headscale-$STAMP.tar.gz"
CHECKSUM="$ARCHIVE.sha256"
[[ ! -e "$ARCHIVE" && ! -e "$CHECKSUM" ]] \
    || { printf 'Backup already exists for timestamp %s.\n' "$STAMP" >&2; exit 1; }

WAS_ACTIVE=false
if systemctl is-active --quiet headscale; then
    WAS_ACTIVE=true
    systemctl stop headscale
fi

BACKUP_COMPLETE=false
finish() {
    local status=$?
    trap - EXIT
    if [[ "$BACKUP_COMPLETE" != true ]]; then
        rm -f -- "$ARCHIVE" "$CHECKSUM"
    fi
    if [[ "$WAS_ACTIVE" == true ]] && ! systemctl start headscale; then
        printf 'ERROR: backup finished but Headscale did not restart.\n' >&2
        status=1
    fi
    exit "$status"
}
trap finish EXIT

tar -C / -czf "$ARCHIVE" etc/headscale var/lib/headscale
tar -tzf "$ARCHIVE" >/dev/null
(cd "$BACKUP_DIR" && sha256sum "$(basename "$ARCHIVE")" > "$(basename "$CHECKSUM")")
chown root:root "$ARCHIVE" "$CHECKSUM"
chmod 0600 "$ARCHIVE" "$CHECKSUM"
BACKUP_COMPLETE=true
printf 'Backup saved (sensitive; store encrypted/off-host): %s\n' "$ARCHIVE" >&2
printf '%s\n' "$ARCHIVE"
