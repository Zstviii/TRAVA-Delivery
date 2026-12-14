import base64
import io
import tempfile
import unittest
from datetime import date
from contextlib import redirect_stderr
from pathlib import Path
from requests.exceptions import ConnectionError as RequestsConnectionError
from unittest.mock import patch

from Module.order_storage import DATABASE_PATH, OrderStore
from Module.web_app import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    WEB_DATABASE_PATH,
    _build_parser,
    create_app,
    main,
)
from Module.web_auth import WebAuthStore
from Module.web_push import VapidConfig


ADMIN_PASSWORD = "Correct-Horse-Battery-1"
STAFF_PASSWORD = "Another-Secure-Password-2"


class WebAppTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "orders.sqlite3"
        self.order_store = OrderStore(self.database_path, passphrase="database-key")
        self.auth_store = WebAuthStore(self.database_path)
        self.admin_id = self.auth_store.create_initial_admin(
            "owner", ADMIN_PASSWORD
        )
        self.app = create_app(self.order_store, self.auth_store)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp_dir.cleanup()

    def login(self, client, username, password):
        token_response = client.get("/api/login")
        self.assertEqual(token_response.status_code, 200)
        response = client.post(
            "/api/login",
            json={"username": username, "password": password},
            headers={"X-Login-CSRF-Token": token_response.json["csrf_token"]},
        )
        self.assertEqual(response.status_code, 200)
        csrf_cookie = client.get_cookie(CSRF_COOKIE)
        self.assertIsNotNone(csrf_cookie)
        return csrf_cookie.value

    def create_order(self, recipient):
        return self.order_store.create_order(
            recipient=recipient,
            phone="+7 900 000-00-00",
            street_address="Ленина, 10",
            order_date=date.today(),
        )

    def test_api_requires_login_and_csrf_and_creates_order(self):
        self.assertEqual(self.client.get("/api/orders").status_code, 401)
        csrf_login = self.client.post(
            "/api/login",
            json={"username": "owner", "password": ADMIN_PASSWORD},
        )
        self.assertEqual(csrf_login.status_code, 400)
        csrf_token = self.login(self.client, "owner", ADMIN_PASSWORD)
        response = self.client.post(
            "/api/orders",
            json={
                "recipient": "Ирина",
                "phone": "+7 900 111-22-33",
                "street_address": "Цветочная, 5",
                "order_date": date.today().isoformat(),
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["error"], "csrf_failed")

        response = self.client.post(
            "/api/orders",
            json={
                "recipient": "Ирина",
                "phone": "+7 900 111-22-33",
                "street_address": "Цветочная, 5",
                "order_date": date.today().isoformat(),
            },
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["order"]["recipient"], "Ирина")
        session_cookie = self.client.get_cookie(SESSION_COOKIE)
        self.assertTrue(session_cookie.http_only)
        self.assertEqual(session_cookie.same_site, "Lax")

    def test_production_app_uses_secure_cookies_and_trusted_hosts(self):
        production_app = create_app(
            self.order_store,
            self.auth_store,
            secure_cookies=True,
            trusted_hosts=["zstvi.ru"],
        )
        production_app.config["TESTING"] = True
        client = production_app.test_client()
        response = client.get("/login", headers={"Host": "zstvi.ru"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Secure", response.headers["Set-Cookie"])
        self.assertEqual(
            client.get("/login", headers={"Host": "unexpected.example"}).status_code,
            400,
        )

    def test_admin_can_edit_and_delete_orders(self):
        order_id = self.create_order("Перед изменением")
        csrf_token = self.login(self.client, "owner", ADMIN_PASSWORD)

        updated = self.client.put(
            f"/api/orders/{order_id}",
            json={
                "recipient": "После изменения",
                "phone": "+7 900 000-00-01",
                "street_address": "Новая улица, 2",
                "order_date": date.today().isoformat(),
                "delivery_time": "12:30",
                "delivery_time_end": "13:30",
                "zone_id": "",
            },
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json["order"]["recipient"], "После изменения")
        self.assertEqual(updated.json["order"]["delivery_time_end"], "13:30")

        deleted = self.client.delete(
            f"/api/orders/{order_id}",
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertIsNone(self.order_store.get_order(order_id))

    def test_florist_cannot_manage_user_accounts(self):
        self.auth_store.create_user(
            "florist", STAFF_PASSWORD, "florist"
        )
        client = self.app.test_client()
        self.login(client, "florist", STAFF_PASSWORD)

        self.assertEqual(client.get("/api/orders").status_code, 200)
        response = client.get("/api/admin/users")
        self.assertEqual(response.status_code, 403)

    def test_courier_sees_only_assigned_orders_and_cannot_change_other_orders(self):
        courier_id = self.order_store.add_courier(
            "Вера", "+7 911 111-11-11"
        )
        other_courier_id = self.order_store.add_courier(
            "Анна", "+7 922 222-22-22"
        )
        self.auth_store.create_user(
            "courier", STAFF_PASSWORD, "courier", courier_id
        )
        own_order = self.create_order("Свой заказ")
        other_order = self.create_order("Чужой заказ")
        self.order_store.assign_courier(own_order, "+7 911 111-11-11")
        self.order_store.assign_courier(other_order, "+7 922 222-22-22")
        self.assertNotEqual(courier_id, other_courier_id)

        client = self.app.test_client()
        csrf_token = self.login(client, "courier", STAFF_PASSWORD)
        listed = client.get("/api/orders")
        self.assertEqual(
            [order["id"] for order in listed.json["orders"]], [own_order]
        )
        self.assertEqual(client.get(f"/api/orders/{own_order}").status_code, 200)
        self.assertEqual(client.get(f"/api/orders/{other_order}").status_code, 404)

        forbidden = client.patch(
            f"/api/orders/{other_order}/status",
            json={"status": "Доставляется"},
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(forbidden.status_code, 404)
        updated = client.patch(
            f"/api/orders/{own_order}/status",
            json={"status": "Доставляется"},
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json["order"]["status"], "Доставляется")

    def test_admin_can_create_courier_and_archive_revokes_its_web_account(self):
        admin_csrf = self.login(self.client, "owner", ADMIN_PASSWORD)
        courier_response = self.client.post(
            "/api/admin/couriers",
            json={"name": "Вера", "phone": "+7 911 111-11-11"},
            headers={"X-CSRF-Token": admin_csrf},
        )
        self.assertEqual(courier_response.status_code, 201)
        courier_id = courier_response.json["courier"]["id"]
        user = self.auth_store.create_user(
            "vera", STAFF_PASSWORD, "courier", courier_id
        )

        courier_client = self.app.test_client()
        self.login(courier_client, "vera", STAFF_PASSWORD)
        self.assertEqual(courier_client.get("/api/orders").status_code, 200)

        archived = self.client.patch(
            f"/api/admin/couriers/{courier_id}/active",
            json={"is_active": False},
            headers={"X-CSRF-Token": admin_csrf},
        )
        self.assertEqual(archived.status_code, 200)
        self.assertFalse(archived.json["courier"]["is_active"])
        self.assertEqual(courier_client.get("/api/orders").status_code, 401)
        self.assertFalse(self.auth_store.get_user(user["id"])["is_active"])
        rejected_reactivation = self.client.patch(
            f"/api/admin/users/{user['id']}/active",
            json={"is_active": True},
            headers={"X-CSRF-Token": admin_csrf},
        )
        self.assertEqual(rejected_reactivation.status_code, 400)
        restored = self.client.patch(
            f"/api/admin/couriers/{courier_id}/active",
            json={"is_active": True},
            headers={"X-CSRF-Token": admin_csrf},
        )
        self.assertEqual(restored.status_code, 200)
        reactivated = self.client.patch(
            f"/api/admin/users/{user['id']}/active",
            json={"is_active": True},
            headers={"X-CSRF-Token": admin_csrf},
        )
        self.assertEqual(reactivated.status_code, 200)

    def test_assignment_and_courier_status_create_private_notifications(self):
        courier_id = self.order_store.add_courier(
            "Вера", "+7 911 111-11-11"
        )
        courier_user = self.auth_store.create_user(
            "vera", STAFF_PASSWORD, "courier", courier_id
        )
        self.auth_store.save_push_subscription(
            courier_user["id"],
            {
                "endpoint": "https://fcm.googleapis.com/send/test",
                "keys": {
                    "p256dh": base64.urlsafe_b64encode(
                        b"\x04" + bytes(range(1, 65))
                    ).decode("ascii").rstrip("="),
                    "auth": base64.urlsafe_b64encode(
                        bytes(range(16))
                    ).decode("ascii").rstrip("="),
                },
            },
        )
        self.app.config["WEB_PUSH_CONFIG"] = VapidConfig(
            Path("/not-read-by-mock.pem"),
            "mailto:admin@example.invalid",
            "public-key",
        )
        order_id = self.create_order("Не показывать в уведомлении")
        admin_csrf = self.login(self.client, "owner", ADMIN_PASSWORD)

        with patch("Module.web_app.send_web_push") as send_push:
            assigned = self.client.patch(
                f"/api/orders/{order_id}/assignment",
                json={"courier_phone": "+7 911 111-11-11"},
                headers={"X-CSRF-Token": admin_csrf},
            )
        send_push.assert_called_once()
        self.assertEqual(assigned.status_code, 200)

        courier_client = self.app.test_client()
        courier_csrf = self.login(courier_client, "vera", STAFF_PASSWORD)
        notifications = courier_client.get("/api/notifications")
        self.assertEqual(notifications.json["unread_count"], 1)
        self.assertIn(
            "назначен вам",
            notifications.json["notifications"][0]["body"],
        )
        self.assertNotIn(
            "Не показывать",
            notifications.json["notifications"][0]["body"],
        )
        notification_id = notifications.json["notifications"][0]["id"]
        marked = courier_client.patch(
            f"/api/notifications/{notification_id}/read",
            headers={"X-CSRF-Token": courier_csrf},
        )
        self.assertEqual(marked.status_code, 200)

        status_response = courier_client.patch(
            f"/api/orders/{order_id}/status",
            json={"status": "Доставляется"},
            headers={"X-CSRF-Token": courier_csrf},
        )
        self.assertEqual(status_response.status_code, 200)
        admin_notifications = self.client.get("/api/notifications")
        self.assertEqual(admin_notifications.json["unread_count"], 1)
        self.assertEqual(
            admin_notifications.json["notifications"][0]["title"],
            "Обновлён статус заказа",
        )

    def test_push_api_stores_subscription_encrypted_for_logged_in_user(self):
        csrf_token = self.login(self.client, "owner", ADMIN_PASSWORD)
        subscription = {
            "endpoint": "https://fcm.googleapis.com/send/browser-token",
            "keys": {
                "p256dh": base64.urlsafe_b64encode(
                    b"\x04" + bytes(range(1, 65))
                ).decode("ascii").rstrip("="),
                "auth": base64.urlsafe_b64encode(
                    bytes(range(16))
                ).decode("ascii").rstrip("="),
            },
        }
        config = self.client.get("/api/push/config")
        self.assertFalse(config.json["enabled"])
        disabled = self.client.post(
            "/api/push/subscriptions",
            json={"subscription": subscription},
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(disabled.status_code, 503)

        self.app.config["WEB_PUSH_CONFIG"] = VapidConfig(
            Path("/not-read-by-mock.pem"),
            "mailto:admin@example.invalid",
            "public-key",
        )
        config = self.client.get("/api/push/config")
        self.assertTrue(config.json["enabled"])
        self.assertEqual(config.json["public_key"], "public-key")

        response = self.client.post(
            "/api/push/subscriptions",
            json={"subscription": subscription},
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(response.status_code, 201)
        status = self.client.post(
            "/api/push/subscriptions/status",
            json={"endpoint": subscription["endpoint"]},
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(status.status_code, 200)
        self.assertTrue(status.json["registered"])
        saved = self.auth_store.list_push_subscriptions(self.admin_id)
        self.assertEqual(saved[0]["endpoint"], subscription["endpoint"])

        with self.order_store._connection() as connection:
            row = connection.execute(
                """
                SELECT endpoint, p256dh, auth
                FROM web_push_subscriptions
                """
            ).fetchone()
        self.assertNotEqual(row["endpoint"], subscription["endpoint"])
        self.assertTrue(row["endpoint"].startswith("enc:v1:"))
        self.assertTrue(row["p256dh"].startswith("enc:v1:"))
        self.assertTrue(row["auth"].startswith("enc:v1:"))

        removed = self.client.delete(
            "/api/push/subscriptions",
            json={"endpoint": subscription["endpoint"]},
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(self.auth_store.list_push_subscriptions(self.admin_id), [])
        status = self.client.post(
            "/api/push/subscriptions/status",
            json={"endpoint": subscription["endpoint"]},
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertFalse(status.json["registered"])

    def test_push_provider_failure_keeps_order_and_in_app_notification(self):
        courier_id = self.order_store.add_courier(
            "Вера", "+7 911 111-11-11"
        )
        courier_user = self.auth_store.create_user(
            "vera", STAFF_PASSWORD, "courier", courier_id
        )
        self.auth_store.save_push_subscription(
            courier_user["id"],
            {
                "endpoint": "https://fcm.googleapis.com/send/test",
                "keys": {
                    "p256dh": base64.urlsafe_b64encode(
                        b"\x04" + bytes(range(1, 65))
                    ).decode("ascii").rstrip("="),
                    "auth": base64.urlsafe_b64encode(
                        bytes(range(16))
                    ).decode("ascii").rstrip("="),
                },
            },
        )
        self.app.config["WEB_PUSH_CONFIG"] = VapidConfig(
            Path("/not-read-by-mock.pem"),
            "mailto:admin@example.invalid",
            "public-key",
        )
        order_id = self.create_order("Push недоступен")
        admin_csrf = self.login(self.client, "owner", ADMIN_PASSWORD)

        with patch(
            "Module.web_app.send_web_push",
            side_effect=RequestsConnectionError("push service unavailable"),
        ):
            assigned = self.client.patch(
                f"/api/orders/{order_id}/assignment",
                json={"courier_phone": "+7 911 111-11-11"},
                headers={"X-CSRF-Token": admin_csrf},
            )

        self.assertEqual(assigned.status_code, 200)
        self.assertEqual(
            self.order_store.get_order(order_id)["courier_id"],
            courier_id,
        )
        courier_client = self.app.test_client()
        self.login(courier_client, "vera", STAFF_PASSWORD)
        notifications = courier_client.get("/api/notifications")
        self.assertEqual(notifications.json["unread_count"], 1)

    def test_service_worker_is_available_at_root_scope(self):
        response = self.client.get("/service-worker.js")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Service-Worker-Allowed"], "/")
        self.assertIn(b"showNotification", response.data)
        response.close()
        manifest = self.client.get("/static/manifest.webmanifest")
        self.assertEqual(manifest.status_code, 200)
        manifest.close()

    def test_admin_can_manage_zones_from_web(self):
        csrf_token = self.login(self.client, "owner", ADMIN_PASSWORD)
        map_page = self.client.get("/zones/map")
        self.assertEqual(map_page.status_code, 200)
        map_script = self.client.get("/static/zones-map.js")
        self.assertEqual(map_script.status_code, 200)
        self.assertIn(b"/api/admin/zones", map_script.data)
        self.assertIn("https://unpkg.com", map_page.headers["Content-Security-Policy"])
        map_script.close()
        map_page.close()

        zone_response = self.client.put(
            "/api/admin/zones",
            json={
                "zones": [
                    {
                        "name": "Центр",
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [
                                [
                                    [49.0, 58.0],
                                    [50.0, 58.0],
                                    [50.0, 59.0],
                                    [49.0, 59.0],
                                ]
                            ],
                        },
                    }
                ]
            },
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(zone_response.status_code, 200)
        self.assertEqual(zone_response.json["zones"][0]["name"], "Центр")
        self.assertEqual(self.client.get("/zones").status_code, 200)

    def test_admin_can_record_courier_history_payments(self):
        courier_id = self.order_store.add_courier(
            "Вера", "+7 911 111-11-11"
        )
        order_id = self.create_order("Доставленный заказ")
        self.order_store.assign_courier(order_id, "+7 911 111-11-11")
        self.order_store.set_order_status_for_courier(
            order_id, courier_id, "Доставляется"
        )
        self.order_store.set_order_status_for_courier(
            order_id, courier_id, "Доставлен"
        )
        csrf_token = self.login(self.client, "owner", ADMIN_PASSWORD)

        history = self.client.get(
            f"/couriers/{courier_id}/history?date={date.today().isoformat()}"
        )
        self.assertEqual(history.status_code, 200)
        self.assertIn("Доставленный заказ".encode(), history.data)

        missing_amount = self.client.post(
            f"/couriers/{courier_id}/history/{order_id}/payment",
            data={
                "csrf_token": csrf_token,
                "delivery_date": date.today().isoformat(),
                "is_paid": "true",
            },
        )
        self.assertEqual(missing_amount.status_code, 302)
        self.assertIn("notice=amount-required", missing_amount.location)
        popup = self.client.get(missing_amount.location)
        self.assertIn(
            "Сначала укажите и сохраните сумму за заказ.".encode(),
            popup.data,
        )

        saved = self.client.post(
            f"/couriers/{courier_id}/history/amounts",
            data={
                "csrf_token": csrf_token,
                "delivery_date": date.today().isoformat(),
                f"amount_{order_id}": "250,50",
            },
        )
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(
            self.order_store.get_order(order_id)["delivery_fee_kopecks"],
            25_050,
        )

        paid = self.client.post(
            f"/couriers/{courier_id}/history/{order_id}/payment",
            data={
                "csrf_token": csrf_token,
                "delivery_date": date.today().isoformat(),
                "is_paid": "true",
            },
        )
        self.assertEqual(paid.status_code, 302)
        self.assertTrue(self.order_store.get_order(order_id)["is_paid"])

    def test_courier_can_view_only_own_read_only_delivery_history(self):
        courier_id = self.order_store.add_courier(
            "Вера", "+7 911 111-11-11"
        )
        other_courier_id = self.order_store.add_courier(
            "Анна", "+7 922 222-22-22"
        )
        order_id = self.create_order("Доставка курьера")
        self.order_store.assign_courier(order_id, "+7 911 111-11-11")
        self.order_store.set_order_status_for_courier(
            order_id, courier_id, "Доставляется"
        )
        self.order_store.set_order_status_for_courier(
            order_id, courier_id, "Доставлен"
        )
        self.auth_store.create_user(
            "courier.history", STAFF_PASSWORD, "courier", courier_id
        )
        client = self.app.test_client()
        self.login(client, "courier.history", STAFF_PASSWORD)

        own_history = client.get(f"/couriers/{courier_id}/history")
        other_history = client.get(f"/couriers/{other_courier_id}/history")
        self.assertEqual(own_history.status_code, 200)
        self.assertIn("Доставка курьера".encode(), own_history.data)
        self.assertNotIn("Сохранить суммы".encode(), own_history.data)
        self.assertEqual(other_history.status_code, 403)

    def test_florist_can_manage_courier_payments_but_not_staff_accounts(self):
        courier_id = self.order_store.add_courier(
            "Вера", "+7 911 111-11-11"
        )
        order_id = self.create_order("Доставка курьера")
        self.order_store.assign_courier(order_id, "+7 911 111-11-11")
        self.order_store.set_order_status_for_courier(
            order_id, courier_id, "Доставляется"
        )
        self.order_store.set_order_status_for_courier(
            order_id, courier_id, "Доставлен"
        )
        self.auth_store.create_user("florist.pay", STAFF_PASSWORD, "florist")
        client = self.app.test_client()
        csrf_token = self.login(client, "florist.pay", STAFF_PASSWORD)

        payments = client.get("/courier-payments")
        history = client.get(f"/couriers/{courier_id}/history")
        self.assertEqual(payments.status_code, 200)
        self.assertIn("Вера".encode(), payments.data)
        self.assertEqual(history.status_code, 200)
        self.assertIn("Сохранить суммы".encode(), history.data)

        saved = client.post(
            f"/couriers/{courier_id}/history/amounts",
            data={
                "csrf_token": csrf_token,
                "delivery_date": date.today().isoformat(),
                f"amount_{order_id}": "250,00",
            },
        )
        self.assertEqual(saved.status_code, 302)
        paid = client.post(
            f"/couriers/{courier_id}/history/{order_id}/payment",
            data={
                "csrf_token": csrf_token,
                "delivery_date": date.today().isoformat(),
                "is_paid": "true",
            },
        )
        self.assertEqual(paid.status_code, 302)
        self.assertTrue(self.order_store.get_order(order_id)["is_paid"])
        self.assertEqual(client.get("/admin/users").status_code, 403)

    def test_courier_dashboard_metrics_are_limited_to_its_deliveries(self):
        courier_id = self.order_store.add_courier(
            "Вера", "+7 911 111-11-11"
        )
        other_courier_id = self.order_store.add_courier(
            "Анна", "+7 922 222-22-22"
        )
        delivered_id = self.create_order("Доставка Веры")
        active_id = self.create_order("Активный заказ Веры")
        other_id = self.create_order("Доставка Анны")
        self.order_store.assign_courier(delivered_id, "+7 911 111-11-11")
        self.order_store.assign_courier(active_id, "+7 911 111-11-11")
        self.order_store.assign_courier(other_id, "+7 922 222-22-22")
        for order_id, assigned_courier in (
            (delivered_id, courier_id),
            (other_id, other_courier_id),
        ):
            self.order_store.set_order_status_for_courier(
                order_id, assigned_courier, "Доставляется"
            )
            self.order_store.set_order_status_for_courier(
                order_id, assigned_courier, "Доставлен"
            )
        self.auth_store.create_user(
            "courier.metrics", STAFF_PASSWORD, "courier", courier_id
        )
        client = self.app.test_client()
        self.login(client, "courier.metrics", STAFF_PASSWORD)

        dashboard = client.get("/")

        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"1</strong>", dashboard.data)
        self.assertIn("История заказов".encode(), dashboard.data)
        self.assertNotIn("Доставка Анны".encode(), dashboard.data)

    def test_browser_login_renders_local_order_dashboard(self):
        login_page = self.client.get("/login")
        self.assertEqual(login_page.status_code, 200)
        login_csrf_cookie = self.client.get_cookie("trava_login_csrf")
        self.assertIsNotNone(login_csrf_cookie)
        response = self.client.post(
            "/login",
            data={
                "username": "owner",
                "password": ADMIN_PASSWORD,
                "login_csrf_token": login_csrf_cookie.value,
            },
        )
        self.assertEqual(response.status_code, 302)
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Новый заказ".encode(), page.data)

    def test_cli_rejects_non_loopback_bind_before_opening_database(self):
        error_output = io.StringIO()
        with patch("Module.web_app._open_order_store") as open_store:
            with redirect_stderr(error_output):
                result = main(["run", "--host", "0.0.0.0"])

        self.assertEqual(result, 1)
        open_store.assert_not_called()
        self.assertIn("только на localhost", error_output.getvalue())

    def test_web_uses_web_database_by_default(self):
        args = _build_parser().parse_args(["run"])
        self.assertEqual(WEB_DATABASE_PATH.name, "orders.sqlite3")
        self.assertEqual(WEB_DATABASE_PATH.parent.name, "data")
        self.assertEqual(WEB_DATABASE_PATH.parent.parent.name, "Module")
        self.assertEqual(DATABASE_PATH, WEB_DATABASE_PATH)
        self.assertEqual(args.database, WEB_DATABASE_PATH)


if __name__ == "__main__":
    unittest.main()
