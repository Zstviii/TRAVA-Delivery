# Production deployment

This directory contains deployment artifacts for the standalone public website:

- `trava.service`: hardened systemd unit for an unprivileged `trava` user;
- `Caddyfile`: HTTPS reverse proxy for `zstvi.ru`.

## Server layout

Use a dedicated checkout such as `/opt/trava/current`, a virtual environment at
`/opt/trava/current/.venv`, and persistent runtime data at `/var/lib/trava`.
The service listens only on `127.0.0.1:5050`; Caddy is the only public web
entry point.

## Installation sequence

On Ubuntu, after reviewing existing services and taking a server configuration
backup, an administrator can apply the artifacts with this sequence:

```sh
sudo adduser --system --group --home /var/lib/trava trava
sudo install -d -o trava -g trava -m 0700 /var/lib/trava /var/backups/trava /etc/trava
sudo install -o root -g root -m 0644 Infrastructure/Deployment/trava.service /etc/systemd/system/trava.service
sudo install -o root -g root -m 0644 Infrastructure/Deployment/Caddyfile /etc/caddy/Caddyfile
sudo systemctl daemon-reload
sudo systemctl enable --now trava.service
sudo systemctl reload caddy
```

Do not run this sequence until the existing service inventory, database path,
and current proxy configuration have been reviewed. If Caddy or another proxy
already serves the VPS, merge the site block instead of overwriting its config.

Create `/etc/trava/trava.env` with mode `0640`, owned by `root:trava`:

```dotenv
TRAVA_DATABASE_PATH=/var/lib/trava/trava_web.sqlite3
TRAVA_TRUSTED_HOSTS=zstvi.ru,www.zstvi.ru
# Optional DaData
# DADATA_API=...
# DADATA_SECRET=...
# Optional Web Push
# TRAVA_VAPID_PRIVATE_KEY_FILE=/var/lib/trava/vapid_private.pem
# TRAVA_VAPID_SUBJECT=mailto:admin@zstvi.ru
```

The default production database is a new SQLite file without field encryption;
the web account passwords are still Argon2-hashed. Do not copy an encrypted
legacy database into this path without first performing an explicit migration.
Do not commit this file or put optional integration secrets in the repository.
Create the first web administrator once, using the database path:

```sh
sudo -u trava env TRAVA_DATABASE_PATH=/var/lib/trava/trava_web.sqlite3 \
  /opt/trava/current/.venv/bin/python -m Module.web_app create-admin \
  --database /var/lib/trava/trava_web.sqlite3
```

## Backup and restore

Stop writes briefly, then create an online SQLite backup with the SQLite CLI:

```sh
install -d -m 0700 /var/backups/trava
sqlite3 /var/lib/trava/trava_web.sqlite3 ".backup '/var/backups/trava/trava_web-$(date +%Y%m%d-%H%M%S).sqlite3'"
chmod 0600 /var/backups/trava/*.sqlite3
```

To restore, stop `trava.service`, preserve the current database, copy the
selected backup to `/var/lib/trava/trava_web.sqlite3`, set ownership to
`trava:trava` and mode `0600`, then start the service and check `/api/health`.
Keep the preserved file as the rollback path until the application is verified.

## DNS and firewall

Point the `zstvi.ru` A/AAAA record to the VPS. Allow inbound TCP 80 and 443
for Caddy and SSH only from the administrator's approved network. Do not open
TCP 5050. Caddy obtains and renews the certificate automatically after DNS
resolves and ports 80/443 are reachable.
