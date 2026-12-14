import argparse
import getpass
import math
import os
import sqlite3
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path
from typing import Any

from pywebpush import WebPushException
from requests.exceptions import RequestException
from flask import (
    Flask,
    abort,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    Response,
    request,
    url_for,
)
from werkzeug.exceptions import HTTPException, SecurityError

from Module.address_lookup import resolve_delivery_address
from Module.data_protection import DataProtectionError
from Module.navigation_links import build_navigation_links
from Module.order_storage import DATABASE_PATH, OrderStore
from Module.web_auth import WebAuthStore
from Module.web_push import load_vapid_config, send_web_push


SESSION_COOKIE = "trava_session"
CSRF_COOKIE = "trava_csrf"
LOGIN_CSRF_COOKIE = "trava_login_csrf"
WEB_DATABASE_PATH = DATABASE_PATH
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
    return {
        **{field: order.get(field) for field in ORDER_FIELDS},
        "navigation_links": build_navigation_links(order),
    }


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
    raw_zone_id = payload.get("zone_id", "")
    if raw_zone_id in (None, ""):
        zone_id = None
    else:
        try:
            zone_id = int(raw_zone_id)
        except (TypeError, ValueError) as error:
            raise ValueError("Некорректная зона доставки.") from error
        if zone_id <= 0:
            raise ValueError("Некорректная зона доставки.")
    coordinates = {}
    for field, minimum, maximum in (
        ("latitude", -90, 90),
        ("longitude", -180, 180),
    ):
        raw_value = payload.get(field)
        if raw_value in (None, ""):
            coordinates[field] = None
            continue
        try:
            coordinate = float(raw_value)
        except (TypeError, ValueError) as error:
            raise ValueError("Некорректные координаты адреса.") from error
        if not math.isfinite(coordinate) or not minimum <= coordinate <= maximum:
            raise ValueError("Координаты адреса вне допустимого диапазона.")
        coordinates[field] = coordinate
    if (coordinates["latitude"] is None) != (
        coordinates["longitude"] is None
    ):
        raise ValueError("Нужно передать обе координаты адреса.")
    zone_source = payload.get("zone_source") or None
    if zone_source is not None and (
        not isinstance(zone_source, str)
        or zone_source not in {"auto", "manual"}
    ):
        raise ValueError("Некорректный источник зоны доставки.")
    zone_detection_status = payload.get(
        "zone_detection_status", "unavailable"
    )
    if not isinstance(zone_detection_status, str) or zone_detection_status not in {
        "unavailable", "low_accuracy", "outside", "ambiguous", "matched",
        "manual", "unassigned",
    }:
        raise ValueError("Некорректный результат определения зоны.")
    if zone_id is not None and zone_source is None:
        zone_source = "manual"
        if zone_detection_status == "unavailable":
            zone_detection_status = "manual"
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
        "zone_id": zone_id,
        "zone_source": zone_source,
        "zone_detection_status": zone_detection_status,
        **coordinates,
    }


def _update_order_values(payload: dict[str, Any]) -> dict[str, object]:
    values = _create_order_values(payload)
    for field in (
        "zone_source",
        "zone_detection_status",
        "latitude",
        "longitude",
    ):
        values.pop(field)
    courier_phone = payload.get("courier_phone", "")
    if not isinstance(courier_phone, str) or len(courier_phone) > 64:
        raise ValueError("Некорректный номер курьера.")
    values["courier_phone"] = courier_phone.strip() or None
    return values


def _parse_payment_amount(value: str) -> int | None:
    normalized = value.strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
    if not normalized:
        return None
    if len(normalized) > 24:
        raise ValueError("Сумма превышает допустимую длину.")
    try:
        amount = Decimal(normalized)
    except InvalidOperation as error:
        raise ValueError("Введите сумму числом, например 250 или 250,50.") from error
    if not amount.is_finite() or amount < 0:
        raise ValueError("Сумма должна быть неотрицательным числом.")
    if amount > Decimal("9999999.99"):
        raise ValueError("Максимальная сумма за заказ — 9 999 999,99 ₽.")
    try:
        has_excess_precision = amount != amount.quantize(Decimal("0.01"))
    except InvalidOperation as error:
        raise ValueError(
            "Укажите сумму не более чем с двумя знаками после запятой."
        ) from error
    if has_excess_precision:
        raise ValueError("Укажите не более двух знаков после запятой.")
    return int(amount * 100)


def _format_payment_amount(amount_kopecks: int | None) -> str:
    if amount_kopecks is None:
        return ""
    rubles, kopecks = divmod(amount_kopecks, 100)
    return f"{rubles:,}".replace(",", " ") + f",{kopecks:02d}"


def create_app(
    order_store: OrderStore,
    auth_store: WebAuthStore,
    *,
    secure_cookies: bool = False,
    trusted_hosts: list[str] | None = None,
) -> Flask:
    app = Flask(__name__, template_folder="templates")
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
    app.config["COOKIE_SECURE"] = secure_cookies
    app.config["TRUSTED_HOSTS"] = trusted_hosts
    auth_store.set_data_cipher(order_store.data_cipher)
    app.config["WEB_PUSH_CONFIG"] = load_vapid_config()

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

    @app.context_processor
    def inject_template_context():
        user = getattr(g, "current_user", None)
        notifications = (
            auth_store.list_notifications(int(user["id"]), limit=10)
            if user is not None
            else []
        )
        return {
            "current_user": user,
            "csrf_token": getattr(g, "csrf_token", ""),
            "role_labels": ROLE_LABELS,
            "notification_items": notifications,
            "unread_notification_count": (
                auth_store.unread_notification_count(int(user["id"]))
                if user is not None
                else 0
            ),
        }

    @app.after_request
    def set_security_headers(response):
        response.headers["Cache-Control"] = "no-store"
        if request.path == "/zones/map":
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' https://unpkg.com; "
                "style-src 'self' 'unsafe-inline' https://unpkg.com; "
                "img-src 'self' data: https://*.tile.openstreetmap.org; "
                "connect-src 'self'; form-action 'self'; "
                "frame-ancestors 'none'; base-uri 'self'; object-src 'none'"
            )
        else:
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
        if isinstance(error, SecurityError):
            return Response("Bad Request", status=status, mimetype="text/plain")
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

    def notify_users(
        users: list[dict[str, object]],
        title: str,
        body: str,
        order_id: int,
    ) -> None:
        for user in users:
            if user["is_active"]:
                user_id = int(user["id"])
                notification_id = auth_store.create_notification(
                    user_id,
                    title,
                    body,
                    order_id=order_id,
                )
                push_config = app.config["WEB_PUSH_CONFIG"]
                if push_config is None:
                    continue
                for subscription in auth_store.list_push_subscriptions(user_id):
                    try:
                        send_web_push(
                            subscription,
                            {
                                "title": title,
                                "body": body,
                                "url": "/",
                                "tag": f"trava-notification-{notification_id}",
                            },
                            push_config,
                        )
                    except WebPushException as error:
                        status = (
                            error.response.status_code
                            if error.response is not None
                            else None
                        )
                        if status in {404, 410}:
                            auth_store.delete_push_subscription(
                                int(subscription["id"])
                            )
                        app.logger.warning(
                            "Web Push delivery failed (HTTP %s); "
                            "in-app notification is retained.",
                            status or "unknown",
                        )
                    except RequestException as error:
                        app.logger.warning(
                            "Web Push network failure (%s); "
                            "in-app notification is retained.",
                            type(error).__name__,
                        )

    def notify_courier_assignment(order: dict[str, object]) -> None:
        courier_id = order.get("courier_id")
        if courier_id is None:
            return
        users = [
            user
            for user in auth_store.list_users()
            if user["role"] == "courier"
            and user["courier_id"] == courier_id
        ]
        notify_users(
            users,
            "Назначен заказ",
            f"Заказ {order['order_no']} назначен вам.",
            int(order["id"]),
        )

    def notify_staff_status(order: dict[str, object]) -> None:
        users = [
            user
            for user in auth_store.list_users()
            if user["role"] in {"admin", "florist"}
        ]
        notify_users(
            users,
            "Обновлён статус заказа",
            f"Заказ {order['order_no']}: {order['status']}.",
            int(order["id"]),
        )

    def set_auth_cookies(response, session_token: str, csrf_token: str):
        response.set_cookie(
            SESSION_COOKIE,
            session_token,
            max_age=8 * 60 * 60,
            httponly=True,
            secure=app.config["COOKIE_SECURE"],
            samesite="Lax",
            path="/",
        )
        response.set_cookie(
            CSRF_COOKIE,
            csrf_token,
            max_age=8 * 60 * 60,
            httponly=False,
            secure=app.config["COOKIE_SECURE"],
            samesite="Lax",
            path="/",
        )
        response.delete_cookie(
            LOGIN_CSRF_COOKIE,
            path="/",
            samesite="Lax",
            secure=app.config["COOKIE_SECURE"],
        )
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
            secure=app.config["COOKIE_SECURE"],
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
        for order in orders:
            order["navigation_links"] = build_navigation_links(order)
        zones = order_store.list_delivery_zones()
        if is_courier:
            delivered_orders = order_store.list_courier_delivery_history(
                int(user["courier_id"]), selected_date
            )
            order_counts = {
                "total": len(delivered_orders),
                "delivered": len(delivered_orders),
            }
        else:
            order_counts = order_store.get_order_counts(selected_date)
        return (
            render_template(
                "dashboard.html",
                current_user=user,
                csrf_token=g.csrf_token,
                selected_date=selected_date.isoformat(),
                orders=orders,
                couriers=couriers,
                zones=zones,
                order_counts=order_counts,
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
            secure=app.config["COOKIE_SECURE"],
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
        response.delete_cookie(SESSION_COOKIE, path="/", samesite="Lax", secure=app.config["COOKIE_SECURE"])
        response.delete_cookie(CSRF_COOKIE, path="/", samesite="Lax", secure=app.config["COOKIE_SECURE"])
        response.delete_cookie(LOGIN_CSRF_COOKIE, path="/", samesite="Lax", secure=app.config["COOKIE_SECURE"])
        return response

    @app.post("/api/logout")
    @login_required
    def api_logout():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        auth_store.logout(request.cookies.get(SESSION_COOKIE))
        response = jsonify(status="ok")
        response.delete_cookie(SESSION_COOKIE, path="/", samesite="Lax", secure=app.config["COOKIE_SECURE"])
        response.delete_cookie(CSRF_COOKIE, path="/", samesite="Lax", secure=app.config["COOKIE_SECURE"])
        response.delete_cookie(LOGIN_CSRF_COOKIE, path="/", samesite="Lax", secure=app.config["COOKIE_SECURE"])
        return response

    @app.get("/api/me")
    @login_required
    def api_me():
        return jsonify(user=g.current_user, csrf_token=g.csrf_token)

    @app.get("/api/notifications")
    @login_required
    def api_list_notifications():
        return jsonify(
            notifications=auth_store.list_notifications(
                int(g.current_user["id"]), limit=50
            ),
            unread_count=auth_store.unread_notification_count(
                int(g.current_user["id"])
            ),
        )

    @app.get("/api/push/config")
    @login_required
    def api_push_config():
        push_config = app.config["WEB_PUSH_CONFIG"]
        return jsonify(
            enabled=push_config is not None,
            public_key=push_config.public_key if push_config else None,
        )

    @app.post("/api/push/subscriptions")
    @login_required
    def api_save_push_subscription():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        if app.config["WEB_PUSH_CONFIG"] is None:
            return _error("Web Push не настроен администратором.", 503)
        try:
            body = _read_object_json()
            auth_store.save_push_subscription(
                int(g.current_user["id"]),
                body.get("subscription"),
            )
        except (ValueError, LookupError) as error:
            return jsonify(error=str(error)), 400
        except HTTPException as error:
            return _error(error.description, error.code)
        return jsonify(status="subscribed"), 201

    @app.delete("/api/push/subscriptions")
    @login_required
    def api_remove_push_subscription():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            body = _read_object_json()
            auth_store.remove_push_subscription(
                int(g.current_user["id"]),
                body.get("endpoint"),
            )
        except ValueError as error:
            return jsonify(error=str(error)), 400
        except HTTPException as error:
            return _error(error.description, error.code)
        return jsonify(status="unsubscribed")

    @app.post("/api/push/subscriptions/status")
    @login_required
    def api_push_subscription_status():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            body = _read_object_json()
            registered = auth_store.has_push_subscription(
                int(g.current_user["id"]),
                body.get("endpoint"),
            )
        except ValueError as error:
            return jsonify(error=str(error)), 400
        except HTTPException as error:
            return _error(error.description, error.code)
        return jsonify(registered=registered)

    @app.get("/service-worker.js")
    def service_worker():
        response = make_response(app.send_static_file("service-worker.js"))
        response.headers["Service-Worker-Allowed"] = "/"
        response.headers["Content-Type"] = "application/javascript"
        return response

    @app.patch("/api/notifications/<int:notification_id>/read")
    @login_required
    def api_mark_notification_read(notification_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            auth_store.mark_notification_read(
                notification_id,
                int(g.current_user["id"]),
            )
        except LookupError:
            return jsonify(error="not_found"), 404
        except ValueError as error:
            return jsonify(error=str(error)), 400
        return jsonify(status="ok")

    @app.post("/notifications/<int:notification_id>/read")
    @login_required
    def mark_notification_read_page(notification_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            auth_store.mark_notification_read(
                notification_id,
                int(g.current_user["id"]),
            )
        except LookupError:
            return _error("Уведомление не найдено.", 404)
        except ValueError as error:
            return _error(str(error), 400)
        return redirect(url_for("dashboard"))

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

    @app.post("/api/address/resolve")
    @roles_required("admin", "florist")
    def api_resolve_address():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            body = _read_object_json()
            address = _text_field(
                body, "address", required=True, maximum=500
            )
            result = resolve_delivery_address(
                address,
                order_store.detect_delivery_zone,
            )
        except ValueError as error:
            return jsonify(error=str(error)), 400
        except RuntimeError as error:
            return jsonify(error=str(error)), 502
        except HTTPException as error:
            return _error(error.description, error.code)
        zone = next(
            (
                item
                for item in order_store.list_delivery_zones()
                if item["id"] == result.zone_id
            ),
            None,
        )
        return jsonify(
            address=result.normalized_address,
            latitude=result.latitude,
            longitude=result.longitude,
            zone_id=result.zone_id,
            zone_name=zone["name"] if zone else None,
            zone_source="auto" if result.zone_id is not None else None,
            zone_detection_status=result.zone_detection_status,
        )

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

    @app.put("/api/orders/<int:order_id>")
    @roles_required("admin", "florist")
    def api_update_order(order_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        previous = order_store.get_order(order_id)
        if previous is None:
            return jsonify(error="not_found"), 404
        try:
            payload = _read_object_json()
            courier_changed = order_store.update_order(
                order_id,
                **_update_order_values(payload),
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
        if courier_changed:
            notify_courier_assignment(order)
        return jsonify(order=_public_order(order))

    @app.delete("/api/orders/<int:order_id>")
    @roles_required("admin", "florist")
    def api_delete_order(order_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            order_store.delete_order(order_id)
        except LookupError:
            return jsonify(error="not_found"), 404
        except ValueError as error:
            return jsonify(error=str(error)), 400
        return jsonify(status="deleted")

    @app.patch("/api/orders/<int:order_id>/assignment")
    @roles_required("admin", "florist")
    def api_assign_order(order_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        previous = order_store.get_order(order_id)
        if previous is None:
            return jsonify(error="not_found"), 404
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
        if previous.get("courier_id") != order.get("courier_id"):
            notify_courier_assignment(order)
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
        if result["changed"]:
            notify_staff_status(result["order"])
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

    @app.get("/api/admin/zones")
    @roles_required("admin")
    def api_list_admin_zones():
        return jsonify(zones=order_store.list_delivery_zones())

    @app.put("/api/admin/zones")
    @roles_required("admin")
    def api_replace_admin_zones():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            body = _read_object_json()
            zones = body.get("zones")
            if not isinstance(zones, list):
                raise ValueError("Ожидался список зон.")
            saved_zones = order_store.replace_delivery_zones(zones)
        except ValueError as error:
            return jsonify(error=str(error)), 400
        except HTTPException as error:
            return _error(error.description, error.code)
        return jsonify(zones=saved_zones)

    @app.put("/api/admin/zones/<int:zone_id>/couriers")
    @roles_required("admin")
    def api_set_zone_couriers(zone_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            body = _read_object_json()
            courier_ids = body.get("courier_ids")
            if not isinstance(courier_ids, list):
                raise ValueError("Ожидался список курьеров.")
            order_store.set_zone_couriers(zone_id, courier_ids)
        except ValueError as error:
            return jsonify(error=str(error)), 400
        except HTTPException as error:
            return _error(error.description, error.code)
        return jsonify(status="ok")

    @app.get("/api/admin/couriers/<int:courier_id>/history")
    @roles_required("admin", "florist")
    def api_courier_history(courier_id: int):
        raw_date = request.args.get("date", date.today().isoformat())
        try:
            selected_date = date.fromisoformat(raw_date)
        except ValueError:
            return jsonify(error="invalid_date"), 400
        if not any(
            int(item["id"]) == courier_id
            for item in order_store.list_couriers(include_archived=True)
        ):
            return jsonify(error="not_found"), 404
        orders = order_store.list_courier_delivery_history(
            courier_id, selected_date
        )
        return jsonify(
            delivery_date=selected_date.isoformat(),
            orders=[_public_order(order) | {
                "delivered_at": order["delivered_at"],
                "delivery_fee_kopecks": order["delivery_fee_kopecks"],
                "is_paid": bool(order["is_paid"]),
                "paid_at": order["paid_at"],
            } for order in orders],
        )

    @app.put("/api/admin/couriers/<int:courier_id>/history/amounts")
    @roles_required("admin", "florist")
    def api_save_courier_amounts(courier_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            body = _read_object_json()
            raw_date = body.get("delivery_date")
            if not isinstance(raw_date, str):
                raise ValueError("Укажите дату доставки.")
            delivery_date = date.fromisoformat(raw_date)
            raw_amounts = body.get("amounts")
            if not isinstance(raw_amounts, dict):
                raise ValueError("Ожидался список сумм по заказам.")
            amounts = {}
            for raw_order_id, amount in raw_amounts.items():
                order_id = int(raw_order_id)
                if (
                    order_id <= 0
                    or isinstance(amount, bool)
                    or (amount is not None and not isinstance(amount, int))
                ):
                    raise ValueError("Некорректная сумма или заказ.")
                amounts[order_id] = amount
            order_store.save_courier_delivery_amounts(
                courier_id, delivery_date, amounts
            )
        except (TypeError, ValueError) as error:
            return jsonify(error=str(error)), 400
        except HTTPException as error:
            return _error(error.description, error.code)
        return jsonify(status="ok")

    @app.patch(
        "/api/admin/couriers/<int:courier_id>/orders/<int:order_id>/payment"
    )
    @roles_required("admin", "florist")
    def api_set_courier_payment(courier_id: int, order_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            body = _read_object_json()
            is_paid = body.get("is_paid")
            if not isinstance(is_paid, bool):
                raise ValueError("Укажите статус оплаты.")
            order_store.set_courier_delivery_paid(
                order_id, courier_id, is_paid
            )
        except (ValueError, LookupError) as error:
            return jsonify(error=str(error)), 400
        except HTTPException as error:
            return _error(error.description, error.code)
        return jsonify(status="ok")

    @app.get("/api/admin/users")
    @roles_required("admin")
    def api_list_users():
        return jsonify(users=auth_store.list_users())

    @app.get("/api/admin/couriers")
    @roles_required("admin")
    def api_list_admin_couriers():
        return jsonify(
            couriers=[
                {
                    "id": courier["id"],
                    "name": courier["name"],
                    "phone": courier["phone"],
                    "is_active": bool(courier["is_active"]),
                }
                for courier in order_store.list_couriers(include_archived=True)
            ]
        )

    @app.post("/api/admin/couriers")
    @roles_required("admin")
    def api_create_courier():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            body = _read_object_json()
            name = _text_field(body, "name", required=True, maximum=200)
            phone = _text_field(body, "phone", required=True, maximum=64)
            courier_id = order_store.add_courier(name, phone)
        except ValueError as error:
            return jsonify(error=str(error)), 400
        except HTTPException as error:
            return _error(error.description, error.code)
        couriers = order_store.list_couriers()
        courier = next(
            item for item in couriers if int(item["id"]) == courier_id
        )
        return jsonify(courier=courier), 201

    @app.patch("/api/admin/couriers/<int:courier_id>/active")
    @roles_required("admin")
    def api_set_courier_active(courier_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            body = _read_object_json()
            is_active = body.get("is_active")
            if not isinstance(is_active, bool):
                raise ValueError("Статус курьера должен быть true или false.")
            if is_active:
                order_store.restore_courier(courier_id)
            else:
                auth_store.deactivate_courier_accounts(courier_id)
                order_store.archive_courier(courier_id)
        except (ValueError, LookupError) as error:
            return jsonify(error=str(error)), 400
        except HTTPException as error:
            return _error(error.description, error.code)
        courier = next(
            (
                item
                for item in order_store.list_couriers(include_archived=True)
                if int(item["id"]) == courier_id
            ),
            None,
        )
        if courier is None:
            return jsonify(error="not_found"), 404
        return jsonify(courier=courier)

    @app.delete("/api/admin/couriers/<int:courier_id>")
    @roles_required("admin")
    def api_delete_courier(courier_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        if not any(
            int(item["id"]) == courier_id
            for item in order_store.list_couriers(include_archived=True)
        ):
            return jsonify(error="not_found"), 404
        auth_store.delete_courier_accounts(courier_id)
        try:
            order_store.delete_courier(courier_id)
        except (ValueError, LookupError) as error:
            return jsonify(error=str(error)), 400
        return jsonify(status="deleted")

    @app.post("/api/admin/users")
    @roles_required("admin")
    def api_create_user():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        courier_id = None
        try:
            body = _read_object_json()
            role = body.get("role")
            display_name = _text_field(body, "display_name", required=True, maximum=200)
            courier_id = None
            if role == "courier":
                phone = _text_field(body, "phone", required=True, maximum=64)
                courier_id = order_store.add_courier(display_name, phone)
            user = auth_store.create_user(
                body.get("username"),
                body.get("password"),
                role,
                courier_id,
                display_name,
            )
        except (ValueError, LookupError) as error:
            if courier_id is not None:
                try:
                    order_store.delete_courier(courier_id)
                except (ValueError, LookupError):
                    pass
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

    @app.get("/orders/<int:order_id>/edit")
    @roles_required("admin", "florist")
    def edit_order_page(order_id: int):
        order = order_store.get_order(order_id)
        if order is None:
            return _error("Заказ не найден.", 404)
        return render_template(
            "order_edit.html",
            order=order,
            couriers=order_store.list_couriers(),
            zones=order_store.list_delivery_zones(),
            error=None,
        )

    @app.post("/orders/<int:order_id>/edit")
    @roles_required("admin", "florist")
    def save_order_page(order_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        previous = order_store.get_order(order_id)
        if previous is None:
            return _error("Заказ не найден.", 404)
        try:
            values = _update_order_values(request.form)
            courier_changed = order_store.update_order(order_id, **values)
        except (ValueError, LookupError) as error:
            order = order_store.get_order(order_id)
            if order is None:
                return _error("Заказ не найден.", 404)
            return render_template(
                "order_edit.html",
                order=order,
                couriers=order_store.list_couriers(),
                zones=order_store.list_delivery_zones(),
                error=str(error),
            ), 400
        order = order_store.get_order(order_id)
        if order is not None and courier_changed:
            notify_courier_assignment(order)
        return redirect(url_for("dashboard", date=values["order_date"].isoformat()))

    @app.get("/orders/<int:order_id>/delete")
    @roles_required("admin", "florist")
    def confirm_delete_order_page(order_id: int):
        order = order_store.get_order(order_id)
        if order is None:
            return _error("Заказ не найден.", 404)
        return render_template("confirm_delete_order.html", order=order)

    @app.post("/orders/<int:order_id>/delete")
    @roles_required("admin", "florist")
    def delete_order_page(order_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            order_store.delete_order(order_id)
        except LookupError:
            return _error("Заказ не найден.", 404)
        return redirect(url_for("dashboard", notice="order-deleted"))

    @app.get("/zones")
    @roles_required("admin")
    def zones_page():
        return render_template(
            "zones.html",
            zones=order_store.list_delivery_zones_with_couriers(),
            couriers=order_store.list_couriers(),
        )

    @app.post("/zones/<int:zone_id>/couriers")
    @roles_required("admin")
    def assign_zone_couriers_page(zone_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            courier_ids = [
                int(value)
                for value in request.form.getlist("courier_ids")
            ]
            order_store.set_zone_couriers(zone_id, courier_ids)
        except ValueError as error:
            return render_template(
                "zones.html",
                zones=order_store.list_delivery_zones_with_couriers(),
                couriers=order_store.list_couriers(),
                error=str(error),
            ), 400
        return redirect(url_for("zones_page"))

    @app.get("/zones/map")
    @roles_required("admin")
    def zones_map_page():
        return render_template("zones_map_web.html")

    def courier_history_response(
        courier_id: int,
        delivery_date: date,
        error: str | None = None,
        status: int = 200,
        notice: str = "",
    ):
        courier = next(
            (
                item
                for item in order_store.list_couriers(include_archived=True)
                if int(item["id"]) == courier_id
            ),
            None,
        )
        if courier is None:
            return _error("Курьер не найден.", 404)
        orders = order_store.list_courier_delivery_history(
            courier_id, delivery_date
        )
        for order in orders:
            order["delivery_fee_display"] = _format_payment_amount(
                order["delivery_fee_kopecks"]
            )
        total_amount = sum(
            int(order["delivery_fee_kopecks"])
            for order in orders
            if order["delivery_fee_kopecks"] is not None
        )
        unpaid_amount = sum(
            int(order["delivery_fee_kopecks"])
            for order in orders
            if not order["is_paid"] and order["delivery_fee_kopecks"] is not None
        )
        missing_amount_count = sum(
            order["delivery_fee_kopecks"] is None for order in orders
        )
        can_manage_history = g.current_user["role"] in {"admin", "florist"}
        overdue_unpaid = (
            order_store.list_courier_unpaid_history(courier_id, delivery_date)
            if can_manage_history
            else []
        )
        return (
            render_template(
                "courier_history.html",
                courier=courier,
                delivery_date=delivery_date.isoformat(),
                orders=orders,
                can_manage_history=can_manage_history,
                total_amount_display=_format_payment_amount(total_amount),
                unpaid_amount_display=_format_payment_amount(unpaid_amount),
                missing_amount_count=missing_amount_count,
                overdue_unpaid=[
                    {
                        **item,
                        "unpaid_total_display": _format_payment_amount(
                            item["unpaid_total"]
                        ),
                    }
                    for item in overdue_unpaid
                ],
                notice=notice,
                error=error,
            ),
            status,
        )

    @app.get("/couriers/<int:courier_id>/history")
    @roles_required("admin", "florist", "courier")
    def courier_history_page(courier_id: int):
        if (
            g.current_user["role"] == "courier"
            and g.current_user["courier_id"] != courier_id
        ):
            return _error("Недостаточно прав.", 403)
        raw_date = request.args.get("date", date.today().isoformat())
        try:
            delivery_date = date.fromisoformat(raw_date)
        except ValueError:
            return _error("Некорректная дата.", 400)
        return courier_history_response(
            courier_id,
            delivery_date,
            notice=request.args.get("notice", ""),
        )

    @app.get("/courier-payments")
    @roles_required("admin", "florist")
    def courier_payments_page():
        return render_template(
            "courier_payments.html",
            couriers=order_store.list_couriers(include_archived=True),
        )

    @app.post("/couriers/<int:courier_id>/history/amounts")
    @roles_required("admin", "florist")
    def save_courier_amounts_page(courier_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        raw_date = request.form.get("delivery_date", "")
        try:
            delivery_date = date.fromisoformat(raw_date)
            orders = order_store.list_courier_delivery_history(
                courier_id, delivery_date
            )
            amounts = {
                int(order["id"]): _parse_payment_amount(
                    request.form.get(f"amount_{order['id']}", "")
                )
                for order in orders
            }
            order_store.save_courier_delivery_amounts(
                courier_id, delivery_date, amounts
            )
        except (ValueError, LookupError) as error:
            try:
                delivery_date = date.fromisoformat(raw_date)
            except ValueError:
                delivery_date = date.today()
            return courier_history_response(
                courier_id, delivery_date, str(error), 400
            )
        return redirect(
            url_for(
                "courier_history_page",
                courier_id=courier_id,
                date=delivery_date.isoformat(),
            )
        )

    @app.post(
        "/couriers/<int:courier_id>/history/<int:order_id>/payment"
    )
    @roles_required("admin", "florist")
    def set_courier_payment_page(courier_id: int, order_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        raw_paid = request.form.get("is_paid")
        if raw_paid not in {"true", "false"}:
            return _error("Некорректный статус оплаты.", 400)
        try:
            order_store.set_courier_delivery_paid(
                order_id, courier_id, raw_paid == "true"
            )
        except (ValueError, LookupError) as error:
            if str(error) == "Сначала укажите и сохраните сумму за заказ.":
                raw_date = request.form.get(
                    "delivery_date", date.today().isoformat()
                )
                try:
                    delivery_date = date.fromisoformat(raw_date)
                except ValueError:
                    return _error("Некорректная дата.", 400)
                return redirect(
                    url_for(
                        "courier_history_page",
                        courier_id=courier_id,
                        date=delivery_date.isoformat(),
                        notice="amount-required",
                    )
                )
            return _error(str(error), 400)
        raw_date = request.form.get("delivery_date", date.today().isoformat())
        try:
            delivery_date = date.fromisoformat(raw_date)
        except ValueError:
            return _error("Некорректная дата.", 400)
        return redirect(
            url_for(
                "courier_history_page",
                courier_id=courier_id,
                date=delivery_date.isoformat(),
            )
        )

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
        previous = order_store.get_order(order_id)
        if previous is None:
            return _error("Заказ не найден.", 404)
        courier_phone = request.form.get("courier_phone", "").strip()
        try:
            order_store.assign_courier(order_id, courier_phone or None)
        except LookupError:
            return _error("Заказ не найден.", 404)
        except ValueError as error:
            return dashboard_response(
                date.today(), error=str(error), status=400
            )
        updated = order_store.get_order(order_id)
        if updated is not None and previous.get("courier_id") != updated.get(
            "courier_id"
        ):
            notify_courier_assignment(updated)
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
            result = order_store.set_order_status_for_courier(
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
        if result["changed"]:
            notify_staff_status(result["order"])
        return redirect(url_for("dashboard", notice="status-updated"))

    def admin_users_page(error: str | None = None, status: int = 200):
        couriers = order_store.list_couriers()
        all_couriers = order_store.list_couriers(include_archived=True)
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
                all_couriers=all_couriers,
                role_labels=ROLE_LABELS,
                error=error,
            ),
            status,
        )

    @app.get("/admin/users")
    @roles_required("admin")
    def admin_users():
        return admin_users_page()

    @app.post("/admin/couriers")
    @roles_required("admin")
    def admin_create_courier():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        try:
            order_store.add_courier(
                request.form.get("name", "").strip(),
                request.form.get("phone", "").strip(),
            )
        except ValueError as error:
            return admin_users_page(str(error), 400)
        return redirect(url_for("admin_users"))

    @app.post("/admin/couriers/<int:courier_id>/active")
    @roles_required("admin")
    def admin_set_courier_active(courier_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        raw_active = request.form.get("is_active")
        if raw_active not in {"true", "false"}:
            return admin_users_page("Некорректный статус курьера.", 400)
        try:
            if raw_active == "true":
                order_store.restore_courier(courier_id)
            else:
                order_store.archive_courier(courier_id)
                auth_store.deactivate_courier_accounts(courier_id)
        except (ValueError, LookupError) as error:
            return admin_users_page(str(error), 400)
        return redirect(url_for("admin_users"))

    @app.post("/admin/couriers/<int:courier_id>/delete")
    @roles_required("admin")
    def admin_delete_courier(courier_id: int):
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        if not any(
            int(item["id"]) == courier_id
            for item in order_store.list_couriers(include_archived=True)
        ):
            return admin_users_page("Курьер не найден.", 404)
        auth_store.delete_courier_accounts(courier_id)
        try:
            order_store.delete_courier(courier_id)
        except (ValueError, LookupError) as error:
            return admin_users_page(str(error), 400)
        return redirect(url_for("admin_users"))

    @app.post("/admin/users")
    @roles_required("admin")
    def admin_create_user():
        csrf_error = require_csrf()
        if csrf_error is not None:
            return csrf_error
        courier_id = None
        try:
            role = request.form.get("role")
            display_name = request.form.get("display_name", "").strip()
            if not display_name or len(display_name) > 200:
                raise ValueError("Укажите имя сотрудника.")
            courier_id = None
            if role == "courier":
                phone = request.form.get("courier_phone", "").strip()
                if not phone:
                    raise ValueError("Для курьера укажите номер телефона.")
                courier_id = order_store.add_courier(display_name, phone)
            auth_store.create_user(
                request.form.get("username"),
                request.form.get("password"),
                role,
                courier_id,
                display_name,
            )
        except (ValueError, LookupError) as error:
            if courier_id is not None:
                try:
                    order_store.delete_courier(courier_id)
                except (ValueError, LookupError):
                    pass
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


def _read_database_passphrase(database_path: Path) -> str | None:
    env_passphrase = os.environ.get("TRAVA_DB_PASSPHRASE")
    if env_passphrase:
        return env_passphrase
    return None


def _open_order_store(database_path: Path) -> OrderStore:
    passphrase = _read_database_passphrase(database_path)
    return OrderStore(database_path, passphrase=passphrase)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Веб-интерфейс и API TRAVA."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    create_admin = commands.add_parser(
        "create-admin",
        help="Создать первую администраторскую учётную запись.",
    )
    create_admin.add_argument(
        "--database", type=Path, default=WEB_DATABASE_PATH
    )
    run = commands.add_parser("run", help="Запустить встроенный сервер для локальной разработки.")
    run.add_argument("--database", type=Path, default=WEB_DATABASE_PATH)
    run.add_argument("--host", default="127.0.0.1")
    run.add_argument("--port", type=int, default=5050)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "run":
            if args.host not in {"127.0.0.1", "localhost", "::1"}:
                raise ValueError(
                    "Встроенный сервер разрешён только на localhost; "
                    "для production используйте Gunicorn за HTTPS reverse proxy."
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
            "(локальная разработка; не production)"
        )
        app.run(
            host=args.host,
            port=args.port,
            debug=False,
            threaded=True,
            use_reloader=False,
        )
    except (
        DataProtectionError,
        OSError,
        RuntimeError,
        sqlite3.Error,
        ValueError,
    ) as error:
        print(f"Ошибка запуска TRAVA Web/API: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
