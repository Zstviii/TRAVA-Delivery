#!/usr/bin/env bash
set -Eeuo pipefail

readonly CONFIG_PATH="/etc/headscale/config.yaml"

if [[ "$EUID" -ne 0 ]]; then
    printf 'Run with sudo: sudo %s\n' "$0" >&2
    exit 1
fi

systemctl is-enabled --quiet headscale \
    || { printf 'Headscale is not enabled for startup.\n' >&2; exit 1; }
systemctl is-active --quiet headscale \
    || { systemctl status headscale --no-pager; exit 1; }

SERVER_URL="$(sed -n 's/^server_url:[[:space:]]*//p' "$CONFIG_PATH" | head -n 1)"
case "$SERVER_URL" in
    https://*) ;;
    *) printf 'Expected an HTTPS server_url in %s.\n' "$CONFIG_PATH" >&2; exit 1 ;;
esac
[[ "$SERVER_URL" != *REQUIRED* ]] \
    || { printf 'Replace deployment placeholders in %s.\n' "$CONFIG_PATH" >&2; exit 1; }

curl --fail --silent --show-error --max-time 15 \
    --retry 5 --retry-connrefused --retry-delay 2 \
    "${SERVER_URL%/}/health" --output /dev/null
printf 'Headscale service, startup enablement, TLS endpoint, and /health check passed.\n'
