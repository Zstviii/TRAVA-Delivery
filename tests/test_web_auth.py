import sqlite3
import tempfile
import unittest
from pathlib import Path

from Module.order_storage import OrderStore
from Module.web_auth import WebAuthStore


class WebAuthStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "orders.sqlite3"
        self.order_store = OrderStore(self.database_path, passphrase="database-key")
        self.auth = WebAuthStore(self.database_path)
        self.admin_id = self.auth.create_initial_admin(
            "owner", "Correct-Horse-Battery-1"
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_user_password_is_hashed_and_login_creates_revocable_session(self):
        user = self.auth.create_user(
            "florist.1", "another-secure-password", "florist"
        )
        login = self.auth.login("FLORIST.1", "another-secure-password")

        self.assertIsNotNone(login)
        session_token, csrf_token, authenticated_user = login
        self.assertEqual(authenticated_user["id"], user["id"])
        session = self.auth.load_session(session_token)
        self.assertEqual(session["user"]["role"], "florist")
        self.assertTrue(self.auth.csrf_is_valid(session, csrf_token))
        self.assertFalse(self.auth.csrf_is_valid(session, "wrong-token"))

        with sqlite3.connect(self.database_path) as connection:
            password_hash = connection.execute(
                "SELECT password_hash FROM web_users WHERE id = ?",
                (user["id"],),
            ).fetchone()[0]
            token_hash = connection.execute(
                "SELECT token_hash FROM web_sessions WHERE user_id = ?",
                (user["id"],),
            ).fetchone()[0]
        self.assertNotEqual(password_hash, "another-secure-password")
        self.assertNotEqual(token_hash, session_token)

        self.auth.set_user_active(user["id"], False, actor_id=self.admin_id)
        self.assertIsNone(self.auth.load_session(session_token))

    def test_account_creation_requires_valid_role_password_and_courier_link(self):
        with self.assertRaisesRegex(ValueError, "12"):
            self.auth.create_user("short-pass", "short", "florist")
        with self.assertRaisesRegex(ValueError, "курьера"):
            self.auth.create_user("courier.1", "another-secure-password", "courier")

        courier_id = self.order_store.add_courier(
            "Курьер", "+7 911 111-11-11"
        )
        courier_user = self.auth.create_user(
            "courier.1",
            "another-secure-password",
            "courier",
            courier_id,
        )
        self.assertEqual(courier_user["courier_id"], courier_id)

    def test_first_admin_is_one_time_and_last_admin_cannot_be_disabled(self):
        with self.assertRaisesRegex(ValueError, "уже создан"):
            self.auth.create_initial_admin("second-admin", "another-secure-password")
        with self.assertRaisesRegex(ValueError, "собственную"):
            self.auth.set_user_active(
                self.admin_id, False, actor_id=self.admin_id
            )
        with self.assertRaisesRegex(ValueError, "последнюю"):
            self.auth.set_user_active(
                self.admin_id, False, actor_id=self.admin_id + 1
            )

    def test_login_failures_lock_account_and_unknown_user_is_rejected(self):
        for _ in range(5):
            self.assertIsNone(self.auth.login("owner", "wrong-password"))
        self.assertIsNone(self.auth.login("owner", "Correct-Horse-Battery-1"))
        self.assertIsNone(self.auth.login("missing", "wrong-password"))

    def test_login_csrf_token_is_one_time_and_bound_to_cookie_value(self):
        token = self.auth.issue_login_token()

        self.assertFalse(self.auth.consume_login_token(token, "different-token"))
        self.assertTrue(self.auth.consume_login_token(token, token))
        self.assertFalse(self.auth.consume_login_token(token, token))


if __name__ == "__main__":
    unittest.main()
