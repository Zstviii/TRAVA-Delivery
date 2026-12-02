#!/usr/bin/env bash
set -euo pipefail

readonly database_path="${TRAVA_DATABASE_PATH:-/var/lib/trava/trava_web.sqlite3}"
readonly backup_dir="${TRAVA_BACKUP_DIR:-/var/backups/trava}"
readonly stamp="$(date -u +%Y%m%d-%H%M%S)"
readonly backup_path="${backup_dir}/trava_web-${stamp}.sqlite3"

[[ -f "$database_path" ]] || { echo "Database not found: $database_path" >&2; exit 1; }
install -d -m 0700 "$backup_dir"
sqlite3 "$database_path" ".backup '$backup_path'"
chown --reference="$database_path" "$backup_path" 2>/dev/null || true
chmod 0600 "$backup_path"
printf '%s\n' "$backup_path"
