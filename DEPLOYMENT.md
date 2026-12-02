# TRAVA standalone production website

TRAVA is deployed as a Flask WSGI application behind Caddy on `zstvi.ru`.
The Flask process remains private on `127.0.0.1:5050`; only Caddy exposes HTTPS.

See [Infrastructure/Deployment/README.md](Infrastructure/Deployment/README.md)
for the systemd unit, Caddy configuration, environment variables, DNS/firewall
requirements, backup and restore procedure.

## Local checks

```sh
python3 -m py_compile Module/*.py
python3 -m unittest discover -s tests -q
```

Production uses `Module.wsgi:app` with Gunicorn. The `python -m Module.web_app
run` command is retained only for local development and never belongs in the
systemd unit.
