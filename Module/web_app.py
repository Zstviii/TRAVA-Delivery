import argparse
import getpass
import os
import sqlite3
import sys
from datetime import date
from functools import wraps
from pathlib import Path
from typing import Any

from flask import (
    Flask,
    abort,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)
from werkzeug.exceptions import HTTPException

from Module.data_protection import InvalidPassphraseError
from Module.order_storage import DATABASE_PATH, OrderStore
from Module.web_auth import WebAuthStore


SESSION_COOKIE = "trava_session"
CSRF_COOKIE = "trava_csrf"
LOGIN_CSRF_COOKIE = "trava_login_csrf"
ORDER_FIELDS = (
    "id",
    "order_no",
    "recipient",
    "phone",
    "street_address",
    "floor",
    "apartment",
    "intercom",
    "order_date",
    "delivery_time",
    "delivery_time_end",
    "status",
    "comment",
    "courier_id",
    "courier_name",
    "courier_phone",
    "zone_id",
    "zone_name",
    "zone_source",
    "zone_detection_status",
    "latitude",
    "longitude",
)
ROLE_LABELS = {
    "admin": "Администратор",
    "florist": "Флорист",
    "courier": "Курьер",
}


def _api_request() -> bool:
    return request.path.startswith("/api/")


def _error(message: str, status: int, code: str | None = None):
    if _api_request():
        return jsonify(error=code or message), status
    return (
        render_template(
            "error.html",
            current_user=getattr(g, "current_user", None),
            message=message,
        ),
        status,
    )


def _public_order(order: dict[str, object]) -> dict[str, object]:
    return {field: order.get(field) for field in ORDER_FIELDS}


def _read_object_json() -> dict[str, Any]:
    if not request.is_json:
        abort(415, description="Ожидается JSON-запрос.")
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400, description="Тело запроса должно быть JSON-объектом.")
    return body


def _text_field(
    payload: dict[str, Any],
    name: str,
    *,
    required: bool = False,
    maximum: int = 500,
) -> str:
    value = payload.get(name, "")
    if not isinstance(value, str) or len(value) > maximum:
        raise ValueError(f"Поле {name} имеет недопустимое значение.")
    if required and not value.strip():
        raise ValueError(f"Заполните поле {name}.")
    return value.strip()


def _create_order_values(payload: dict[str, Any]) -> dict[str, object]:
    raw_date = payload.get("order_date")
    if not isinstance(raw_date, str):
        raise ValueError("Укажите дату заказа в формате YYYY-MM-DD.")
    try:
        order_date = date.fromisoformat(raw_date)
    except ValueError as error:
        raise ValueError("Некорректная дата заказа.") from error
    return {
        "recipient": _text_field(payload, "recipient", required=True, maximum=200),
        "phone": _text_field(payload, "phone", required=True, maximum=64),
        "street_address": _text_field(
            payload, "street_address", required=True, maximum=500
        ),
        "floor": _text_field(payload, "floor", maximum=32),
        "apartment": _text_field(payload, "apartment", maximum=32),
        "intercom": _text_field(payload, "intercom", maximum=64),
        "order_date": order_date,
        "delivery_time": _text_field(payload, "delivery_time", maximum=5),
        "delivery_time_end": _text_field(
            payload, "delivery_time_end", maximum=5
        ),
        "comment": _text_field(payload, "comment", maximum=2000),
    }


def create_app(order_store: OrderStore, auth_store: WebAuthStore) -> Flask:
    app = Flask(__name__, template_folder="templates")
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024

    @app.before_request
    def load_current_session():
        session = auth_store.load_session(request.cookies.get(SESSION_COOKIE))
        g.web_session = session
        g.current_user = session["user"] if session else None
        csrf_cookie = request.cookies.get(CSRF_COOKIE)
        g.csrf_token = (
            csrf_cookie
            if session and auth_store.csrf_is_valid(session, csrf_cookie)
            else ""
        )

    @app.after_request
    def set_security_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            "form-action 'self'; frame-ancestors 'none'; "
            "base-uri 'self'; object-src 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    @app.errorhandler(400)
    @app.errorhandler(401)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(405)
    @app.errorhandler(413)
    @app.errorhandler(415)
    def handle_http_error(error):
        status = error.code
        description = getattr(error, "description", "Запрос не выполнен.")
        return _error(description, status, code=f"http_{status}")

    def csrf_is_valid() -> bool:
        if g.web_session is None:
            return False
        token = request.form.get("csrf_token") or request.headers.get(
            "X-CSRF-Token"
        )
        return auth_store.csrf_is_valid(g.web_session, token)

    def login_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if g.current_user is None:
                if _api_request():
                    return jsonify(error="authentication_required"), 401
                return redirect(url_for("login"))
            return view(*args, **kwargs)

        return wrapped

    def roles_required(*roles: str):
        def decorate(view):
            @wraps(view)
            @login_required
            def wrapped(*args, **kwargs):
                if g.current_user["role"] not in roles:
                    return _error("Недостаточно прав.", 403, "forbidden")
                return view(*args, **kwargs)

            return wrapped

        return decorate

    def require_csrf():
        if not csrf_is_valid():
            return _error("CSRF-проверка не пройдена.", 400, "csrf_failed")
        return None

    def set_auth_cookies(response, session_token: str, csrf_token: str):
        response.set_cookie(
            SESSION_COOKIE,
            session_token,
            max_age=8 * 60 * 60,
            httponly=True,
            secure=False,
            samesite="Lax",
            path="/",
        )
        response.set_cookie(
            CSRF_COOKIE,
            csrf_token,
            max_age=8 * 60 * 60,
            httponly=False,
            secure=False,
            samesite="Lax",
            path="/",
        )
        response.delete_cookie(LOGIN_CSRF_COOKIE, path="/", samesite="Lax")
        return response

    def login_page(error: str | None = None, status: int = 200):
        login_token = auth_store.issue_login_token()
        response = make_response(
            render_template(
                "login.html",
                error=error,
                login_csrf_token=login_token,
            ),
            status,
        )
        response.set_cookie(
            LOGIN_CSRF_COOKIE,
            login_token,
            max_age=10 * 60,
            httponly=False,
            secure=False,
            samesite="Lax",
            path="/",
        )
        return response

    def dashboard_response(
        selected_date: date,
        *,
        error: str | None = None,
        status: int = 200,
    ):
        user = g.current_user
        is_courier = user["role"] == "courier"
        if is_courier:
            if user["courier_id"] is None:
                return _error("Для аккаунта не связан профиль курьера.", 403)
            orders = order_store.list_orders_for_courier(
                int(user["courier_id"]), selected_date
            )
            couriers = []
        else:
            orders = order_store.list_orders(selected_date)
            couriers = order_store.list_couriers()
        return (
            render_template(
                "dashboard.html",
                current_user=user,
                csrf_token=g.csrf_token,
                selected_date=selected_date.isoformat(),
                orders=orders,
                couriers=couriers,
                is_courier=is_courier,
                role_labels=ROLE_LABELS,
                error=error,
                notice=request.args.get("notice", ""),
            ),
            status,
        )

    @app.get("/api/health")
    def api_health():
        order_store.get_order_counts(date.today())
        return jsonify(status="ok")

    @app.get("/login")
    def login():
        if g.current_user is not None:
            return redirect(url_for("dashboard"))
        return login_page()

    @app.post("/login")
    def login_post():
        if not auth_store.consume_login_token(
            request.cookies.get(LOGIN_CSRF_COOKIE),
            request.form.get("login_csrf_token"),
        ):
            return login_page("Форма устарела. Попробуйте войти ещё раз.", 400)
        login_result = auth_store.login(
            request.form.get("username"),
            request.form.get("password"),
        )
        if login_result is None:
            return login_page("Неверный логин или пароль.", 401)
        session_token, csrf_token, _user = login_result
        response = redirect(url_for("dashboard"))
        return set_auth_cookies(response, session_token, csrf_token)

    @app.get("/api/login")
    def api_login_token():
        login_token = auth_store.issue_login_token()
        response = jsonify(csrf_token=login_token)
        response.set_cookie(
            LOGIN_CSRF_COOKIE,
            login_token,
            max_age=10 * 60,
            httponly=False,
            secure=False,
            samesite="Lax",
            path="/",
        )
        return response

    @app.post("/api/login")
    def api_login():
        if not auth_store.consume_login_token(
            request.cookies.get(LOGIN_CSRF_COOKIE),
            request.headers.get("X-Login-CSRF-Token"),
        ):
            return jsonify(error="csrf_failed"), 400
        try:
            body = _read_object_json()
        except HTTPException as error:
            return _error(error.description, error.code)
        login_result = auth_store.login(body.get("username"), body.get("password"))
        if login_result is None:
            return jsonify(error="invalid_credentials"), 401
        session_token, csrf_token, user = login_result
        response = jsonify(user=user, csrf_token=csrf_token)
        return set_auth_cookies(response, session_token, csrf_token)

    @app.get("/")
    @login_required
    def dashboard():
        raw_date = request.args.get("date", date.today().isoformat())
        try:
            selected_date = date.fromisoformat(raw_date)
        except ValueError:
            return _error("Некорректная дата.", 400)
        return dashboard_response(selected_date)

    @app.post("/logout")
    @login_required
    def logout():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        auth_store.logout(request.cookies.get(SESSION_COOKIE))
        response = redirect(url_for("login"))
        response.delete_cookie(SESSION_COOKIE, path="/", samesite="Lax")
        response.delete_cookie(CSRF_COOKIE, path="/", samesite="Lax")
        response.delete_cookie(LOGIN_CSRF_COOKIE, path="/", samesite="Lax")
        return response

    @app.post("/api/logout")
    @login_required
    def api_logout():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        auth_store.logout(request.cookies.get(SESSION_COOKIE))
        response = jsonify(status="ok")
        response.delete_cookie(SESSION_COOKIE, path="/", samesite="Lax")
        response.delete_cookie(CSRF_COOKIE, path="/", samesite="Lax")
        response.delete_cookie(LOGIN_CSRF_COOKIE, path="/", samesite="Lax")
        return response

    @app.get("/api/me")
    @login_required
    def api_me():
        return jsonify(user=g.current_user, csrf_token=g.csrf_token)

    @app.get("/api/orders")
    @roles_required("admin", "florist", "courier")
    def api_list_orders():
        raw_date = request.args.get("date", date.today().isoformat())
        try:
            selected_date = date.fromisoformat(raw_date)
        except ValueError:
            return jsonify(error="invalid_date"), 400
        if g.current_user["role"] == "courier":
            courier_id = g.current_user["courier_id"]
            if courier_id is None:
                return jsonify(error="courier_profile_missing"), 403
            orders = order_store.list_orders_for_courier(
                int(courier_id), selected_date
            )
        else:
            orders = order_store.list_orders(selected_date)
        return jsonify(orders=[_public_order(order) for order in orders])

    @app.post("/api/orders")
    @roles_required("admin", "florist")
    def api_create_order():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            payload = _read_object_json()
            order_id = order_store.create_order(**_create_order_values(payload))
        except ValueError as error:
            return jsonify(error=str(error)), 400
        except HTTPException as error:
            return _error(error.description, error.code)
        order = order_store.get_order(order_id)
        if order is None:
            return jsonify(error="not_found"), 404
        return jsonify(order=_public_order(order)), 201

    @app.get("/api/orders/<int:order_id>")
    @roles_required("admin", "florist", "courier")
    def api_get_order(order_id: int):
        if g.current_user["role"] == "courier":
            courier_id = g.current_user["courier_id"]
            if courier_id is None:
                return jsonify(error="courier_profile_missing"), 403
            order = order_store.get_order_for_courier(order_id, int(courier_id))
        else:
            order = order_store.get_order(order_id)
        if order is None:
            return jsonify(error="not_found"), 404
        return jsonify(order=_public_order(order))

    @app.patch("/api/orders/<int:order_id>/assignment")
    @roles_required("admin", "florist")
    def api_assign_order(order_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            payload = _read_object_json()
            courier_phone = payload.get("courier_phone")
            if courier_phone is not None and not isinstance(courier_phone, str):
                raise ValueError("Некорректный номер курьера.")
            order_store.assign_courier(
                order_id, courier_phone.strip() if courier_phone else None
            )
        except LookupError:
            return jsonify(error="not_found"), 404
        except ValueError as error:
            return jsonify(error=str(error)), 400
        except HTTPException as error:
            return _error(error.description, error.code)
        order = order_store.get_order(order_id)
        if order is None:
            return jsonify(error="not_found"), 404
        return jsonify(order=_public_order(order))

    @app.patch("/api/orders/<int:order_id>/status")
    @roles_required("courier")
    def api_update_courier_order(order_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            payload = _read_object_json()
            courier_id = g.current_user["courier_id"]
            if courier_id is None:
                return jsonify(error="courier_profile_missing"), 403
            result = order_store.set_order_status_for_courier(
                order_id,
                int(courier_id),
                payload.get("status"),
            )
        except LookupError:
            return jsonify(error="not_found"), 404
        except ValueError as error:
            return jsonify(error=str(error)), 400
        except HTTPException as error:
            return _error(error.description, error.code)
        return jsonify(
            changed=result["changed"],
            order=_public_order(result["order"]),
        )

    @app.get("/api/couriers")
    @roles_required("admin", "florist")
    def api_list_couriers():
        couriers = order_store.list_couriers()
        return jsonify(
            couriers=[
                {"id": c["id"], "name": c["name"], "phone": c["phone"]}
                for c in couriers
            ]
        )

    @app.get("/api/admin/users")
    @roles_required("admin")
    def api_list_users():
        return jsonify(users=auth_store.list_users())

    @app.post("/api/admin/users")
    @roles_required("admin")
    def api_create_user():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            body = _read_object_json()
            courier_id = body.get("courier_id")
            if courier_id is not None and (
                isinstance(courier_id, bool) or not isinstance(courier_id, int)
            ):
                raise ValueError("Некорректный идентификатор курьера.")
            user = auth_store.create_user(
                body.get("username"),
                body.get("password"),
                body.get("role"),
                courier_id,
            )
        except (ValueError, LookupError) as error:
            return jsonify(error=str(error)), 400
        except HTTPException as error:
            return _error(error.description, error.code)
        return jsonify(user=user), 201

    @app.patch("/api/admin/users/<int:user_id>/active")
    @roles_required("admin")
    def api_set_user_active(user_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            body = _read_object_json()
            auth_store.set_user_active(
                user_id,
                body.get("is_active"),
                actor_id=int(g.current_user["id"]),
            )
        except (ValueError, LookupError) as error:
            return jsonify(error=str(error)), 400
        except HTTPException as error:
            return _error(error.description, error.code)
        return jsonify(user=auth_store.get_user(user_id))

    @app.post("/orders")
    @roles_required("admin", "florist")
    def create_order_page():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            values = _create_order_values(request.form)
            order_store.create_order(**values)
        except ValueError as error:
            return dashboard_response(
                date.today(), error=str(error), status=400
            )
        return redirect(url_for("dashboard", notice="order-created"))

    @app.post("/orders/<int:order_id>/assignment")
    @roles_required("admin", "florist")
    def assign_order_page(order_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        courier_phone = request.form.get("courier_phone", "").strip()
        try:
            order_store.assign_courier(order_id, courier_phone or None)
        except LookupError:
            return _error("Заказ не найден.", 404)
        except ValueError as error:
            return dashboard_response(
                date.today(), error=str(error), status=400
            )
        return redirect(url_for("dashboard", notice="assignment-updated"))

    @app.post("/orders/<int:order_id>/status")
    @roles_required("courier")
    def update_courier_order_page(order_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        courier_id = g.current_user["courier_id"]
        if courier_id is None:
            return _error("Для аккаунта не связан профиль курьера.", 403)
        try:
            order_store.set_order_status_for_courier(
                order_id,
                int(courier_id),
                request.form.get("status"),
            )
        except LookupError:
            return _error("Заказ не найден.", 404)
        except ValueError as error:
            return dashboard_response(
                date.today(), error=str(error), status=400
            )
        return redirect(url_for("dashboard", notice="status-updated"))

    def admin_users_page(error: str | None = None, status: int = 200):
        couriers = order_store.list_couriers()
        couriers_by_id = {int(courier["id"]): courier for courier in couriers}
        users = [
            {
                **user,
                "courier_name": (
                    couriers_by_id.get(int(user["courier_id"]), {}).get("name")
                    if user["courier_id"] is not None
                    else None
                ),
            }
            for user in auth_store.list_users()
        ]
        return (
            render_template(
                "admin_users.html",
                current_user=g.current_user,
                csrf_token=g.csrf_token,
                users=users,
                couriers=couriers,
                role_labels=ROLE_LABELS,
                error=error,
            ),
            status,
        )

    @app.get("/admin/users")
    @roles_required("admin")
    def admin_users():
        return admin_users_page()

    @app.post("/admin/users")
    @roles_required("admin")
    def admin_create_user():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        raw_courier_id = request.form.get("courier_id", "").strip()
        try:
            courier_id = int(raw_courier_id) if raw_courier_id else None
            auth_store.create_user(
                request.form.get("username"),
                request.form.get("password"),
                request.form.get("role"),
                courier_id,
            )
        except (ValueError, LookupError) as error:
            return admin_users_page(str(error), 400)
        return redirect(url_for("admin_users"))

    @app.post("/admin/users/<int:user_id>/active")
    @roles_required("admin")
    def admin_set_user_active(user_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        raw_active = request.form.get("is_active")
        if raw_active not in {"true", "false"}:
            return admin_users_page("Некорректный статус пользователя.", 400)
        active = raw_active == "true"
        try:
            auth_store.set_user_active(
                user_id,
                active,
                actor_id=int(g.current_user["id"]),
            )
        except (ValueError, LookupError) as error:
            return admin_users_page(str(error), 400)
        return redirect(url_for("admin_users"))

    return app


def _read_database_passphrase(database_path: Path) -> str:
    env_passphrase = os.environ.get("TRAVA_DB_PASSPHRASE")
    if env_passphrase:
        return env_passphrase
    passphrase = getpass.getpass("Мастер-пароль локальной базы TRAVA: ")
    if not passphrase:
        raise ValueError("Мастер-пароль не может быть пустым.")
    if not OrderStore.has_encryption_metadata(database_path):
        confirmation = getpass.getpass("Повторите мастер-пароль новой базы: ")
        if passphrase != confirmation:
            raise ValueError("Мастер-пароли не совпадают.")
    return passphrase


def _open_order_store(database_path: Path) -> OrderStore:
    passphrase = _read_database_passphrase(database_path)
    return OrderStore(database_path, passphrase=passphrase)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Локальный веб-интерфейс и API TRAVA."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    create_admin = commands.add_parser(
        "create-admin",
        help="Создать первую администраторскую учётную запись.",
    )
    create_admin.add_argument(
        "--database", type=Path, default=DATABASE_PATH
    )
    run = commands.add_parser("run", help="Запустить локальный веб/API сервер.")
    run.add_argument("--database", type=Path, default=DATABASE_PATH)
    run.add_argument("--host", default="127.0.0.1")
    run.add_argument("--port", type=int, default=5050)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "run":
            if args.host not in {"127.0.0.1", "localhost", "::1"}:
                raise ValueError(
                    "Безопасный запуск пока разрешён только на localhost. "
                    "Не публикуйте веб-сервис без отдельной настройки HTTPS."
                )
            if not 1 <= args.port <= 65535:
                raise ValueError("Порт должен быть в диапазоне 1–65535.")

        order_store = _open_order_store(args.database)
        auth_store = WebAuthStore(args.database)
        if args.command == "create-admin":
            username = input("Имя администратора: ")
            password = getpass.getpass("Пароль веб-аккаунта (не короче 12 символов): ")
            confirmation = getpass.getpass("Повторите пароль веб-аккаунта: ")
            if password != confirmation:
                raise ValueError("Пароли веб-аккаунта не совпадают.")
            auth_store.create_initial_admin(username, password)
            print("Учётная запись администратора создана.")
            return 0

        if not auth_store.has_active_admin():
            raise ValueError(
                "Нет активного администратора. Сначала выполните команду create-admin."
            )
        app = create_app(order_store, auth_store)
        displayed_host = f"[{args.host}]" if ":" in args.host else args.host
        print(
            f"TRAVA Web/API: http://{displayed_host}:{args.port}/ "
            "(только этот Mac)"
        )
        app.run(
            host=args.host,
            port=args.port,
            debug=False,
            threaded=True,
            use_reloader=False,
        )
    except (InvalidPassphraseError, OSError, sqlite3.Error, ValueError) as error:
        print(f"Ошибка запуска TRAVA Web/API: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
