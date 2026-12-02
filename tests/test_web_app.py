import io
import tempfile
import unittest
from datetime import date
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from Module.order_storage import OrderStore
from Module.web_app import CSRF_COOKIE, SESSION_COOKIE, create_app, main
from Module.web_auth import WebAuthStore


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
        self.assertNotIn(
            "courier_telegram_chat_id", response.json["order"]
        )
        session_cookie = self.client.get_cookie(SESSION_COOKIE)
        self.assertTrue(session_cookie.http_only)
        self.assertEqual(session_cookie.same_site, "Lax")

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


if __name__ == "__main__":
    unittest.main()
