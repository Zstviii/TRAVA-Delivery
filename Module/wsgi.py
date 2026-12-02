"""Production WSGI entry point. Runtime secrets come from the service environment."""

import os
from pathlib import Path

from werkzeug.middleware.proxy_fix import ProxyFix

from Module.order_storage import OrderStore
from Module.web_app import create_app
from Module.web_auth import WebAuthStore


def build_app():
    passphrase = os.environ.get("TRAVA_DB_PASSPHRASE", "")
    if not passphrase:
        raise RuntimeError("TRAVA_DB_PASSPHRASE must be set in the service environment.")

    database_setting = os.environ.get("TRAVA_DATABASE_PATH", "").strip()
    if not database_setting:
        raise RuntimeError("TRAVA_DATABASE_PATH must point to persistent storage.")
    database_path = Path(database_setting).expanduser()
    if not database_path.is_absolute():
        raise RuntimeError("TRAVA_DATABASE_PATH must be an absolute path.")

    trusted_hosts = [
        hostname.strip()
        for hostname in os.environ.get("TRAVA_TRUSTED_HOSTS", "").split(",")
        if hostname.strip()
    ]
    if not trusted_hosts:
        raise RuntimeError("TRAVA_TRUSTED_HOSTS must list the public website hostnames.")

    orders = OrderStore(database_path, passphrase=passphrase)
    auth = WebAuthStore(database_path)
    app = create_app(
        orders,
        auth,
        secure_cookies=True,
        trusted_hosts=trusted_hosts,
    )
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    return app


app = build_app()
