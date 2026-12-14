import hashlib
import hmac
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Iterator

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, VerifyMismatchError

from Module.data_protection import PersonalDataCipher
from Module.web_push import validate_push_endpoint, validate_push_subscription

ROLES = {"admin", "florist", "courier"}
SESSION_LIFETIME = timedelta(hours=8)
LOGIN_LOCKOUT = timedelta(minutes=15)
MAX_FAILED_LOGINS = 5
USERNAME_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{2,31}\Z")


class AuthenticationError(ValueError):
    pass


class WebAuthStore:
    def __init__(
        self,
        database_path: str | Path,
        *,
        data_cipher: PersonalDataCipher | None = None,
    ):
        self.database_path = Path(database_path)
        self.hasher = PasswordHasher()
        self._dummy_hash = self.hasher.hash(secrets.token_urlsafe(32))
        self.data_cipher = data_cipher
        self._initialize()

    def _connect(self):
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def set_data_cipher(self, data_cipher: PersonalDataCipher) -> None:
        self.data_cipher = data_cipher

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS web_users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    display_name TEXT NOT NULL DEFAULT '',
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL
                        CHECK (role IN ('admin', 'florist', 'courier')),
                    courier_id INTEGER REFERENCES couriers(id)
                        ON DELETE SET NULL,
                    is_active INTEGER NOT NULL DEFAULT 1
                        CHECK (is_active IN (0, 1)),
                    failed_attempts INTEGER NOT NULL DEFAULT 0,
                    locked_until TEXT,
                    created_at TEXT NOT NULL,
                    last_login_at TEXT,
                    CHECK (
                        (role = 'courier' AND courier_id IS NOT NULL)
                        OR (role != 'courier' AND courier_id IS NULL)
                    )
                );

                CREATE TABLE IF NOT EXISTS web_sessions (
                    token_hash TEXT PRIMARY KEY,
                    csrf_hash TEXT NOT NULL,
                    user_id INTEGER NOT NULL
                        REFERENCES web_users(id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS web_login_tokens (
                    token_hash TEXT PRIMARY KEY,
                    expires_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS web_notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL
                        REFERENCES web_users(id) ON DELETE CASCADE,
                    order_id INTEGER REFERENCES orders(id) ON DELETE SET NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    read_at TEXT
                );
                CREATE TABLE IF NOT EXISTS web_push_subscriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL
                        REFERENCES web_users(id) ON DELETE CASCADE,
                    endpoint_lookup TEXT NOT NULL UNIQUE,
                    endpoint TEXT NOT NULL,
                    p256dh TEXT NOT NULL,
                    auth TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_web_sessions_user
                    ON web_sessions(user_id);
                CREATE INDEX IF NOT EXISTS idx_web_sessions_expiry
                    ON web_sessions(expires_at);
                CREATE INDEX IF NOT EXISTS idx_web_login_tokens_expiry
                    ON web_login_tokens(expires_at);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_web_users_courier
                    ON web_users(courier_id)
                    WHERE role = 'courier' AND courier_id IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_web_notifications_user
                    ON web_notifications(user_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_web_push_subscriptions_user
                    ON web_push_subscriptions(user_id);
                """
            )
            web_user_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(web_users)")
            }
            if "display_name" not in web_user_columns:
                connection.execute(
                    "ALTER TABLE web_users ADD COLUMN display_name TEXT NOT NULL DEFAULT ''"
                )

    @staticmethod
    def normalize_username(username: object) -> str:
        if not isinstance(username, str):
            raise ValueError("Укажите имя пользователя.")
        normalized = username.strip().lower()
        if not USERNAME_PATTERN.fullmatch(normalized):
            raise ValueError(
                "Имя пользователя: 3–32 латинских буквы, цифры, '.', '_' или '-'."
            )
        return normalized

    @staticmethod
    def validate_password(password: object) -> str:
        if not isinstance(password, str) or not 12 <= len(password) <= 128:
            raise ValueError("Пароль должен содержать от 12 до 128 символов.")
        return password

    def _insert_user(
        self,
        connection: sqlite3.Connection,
        username: str,
        password_hash: str,
        role: str,
        courier_id: int | None,
        display_name: str = "",
    ) -> int:
        now = datetime.now(UTC).isoformat()
        try:
            cursor = connection.execute(
                """
                INSERT INTO web_users (
                    username, display_name, password_hash, role, courier_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (username, display_name, password_hash, role, courier_id, now),
            )
        except sqlite3.IntegrityError as error:
            raise ValueError(
                "Имя занято или связь с курьером некорректна."
            ) from error
        return int(cursor.lastrowid)

    def create_initial_admin(self, username: object, password: object) -> int:
        normalized = self.normalize_username(username)
        password = self.validate_password(password)
        password_hash = self.hasher.hash(password)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM web_users WHERE role = 'admin' LIMIT 1"
            ).fetchone():
                raise ValueError("Первый администратор уже создан.")
            return self._insert_user(
                connection, normalized, password_hash, "admin", None
            )

    def create_user(
        self,
        username: object,
        password: object,
        role: object,
        courier_id: object = None,
        display_name: object = None,
    ) -> dict[str, object]:
        normalized = self.normalize_username(username)
        password = self.validate_password(password)
        if not isinstance(role, str) or role not in ROLES:
            raise ValueError("Выберите допустимую роль.")
        if display_name is None:
            normalized_display_name = ""
        elif not isinstance(display_name, str):
            raise ValueError("Укажите имя сотрудника.")
        else:
            normalized_display_name = display_name.strip()
            if len(normalized_display_name) > 200:
                raise ValueError("Имя сотрудника не должно превышать 200 символов.")

        normalized_courier_id: int | None = None
        if role == "courier":
            if (
                isinstance(courier_id, bool)
                or not isinstance(courier_id, int)
                or courier_id <= 0
            ):
                raise ValueError("Для курьера выберите запись курьера.")
            normalized_courier_id = courier_id
        elif courier_id is not None:
            raise ValueError("Связать запись курьера можно только с ролью courier.")

        password_hash = self.hasher.hash(password)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM web_users WHERE role = 'admin' AND is_active = 1"
            ).fetchone() is None:
                raise ValueError("Сначала создайте активную учётную запись admin.")
            if normalized_courier_id is not None and connection.execute(
                "SELECT 1 FROM couriers WHERE id = ? AND is_active = 1",
                (normalized_courier_id,),
            ).fetchone() is None:
                raise ValueError("Активная запись курьера не найдена.")
            user_id = self._insert_user(
                connection,
                normalized,
                password_hash,
                str(role),
                normalized_courier_id,
                normalized_display_name,
            )
        return self.get_user(user_id)

    def get_user(self, user_id: int) -> dict[str, object]:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT id, username, display_name, role, courier_id, is_active, created_at,
                       last_login_at
                FROM web_users WHERE id = ?
                """,
                (user_id,),
            ).fetchone()
        if row is None:
            raise LookupError("Пользователь не найден.")
        return dict(row)

    def list_users(self) -> list[dict[str, object]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, username, display_name, role, courier_id, is_active, created_at,
                       last_login_at
                FROM web_users ORDER BY username COLLATE NOCASE, id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def has_active_admin(self) -> bool:
        with self._connection() as connection:
            return connection.execute(
                "SELECT 1 FROM web_users WHERE role = 'admin' AND is_active = 1"
            ).fetchone() is not None

    def issue_login_token(self) -> str:
        token = secrets.token_urlsafe(32)
        now = datetime.now(UTC)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM web_login_tokens WHERE expires_at <= ?",
                (now.isoformat(),),
            )
            connection.execute(
                "INSERT INTO web_login_tokens (token_hash, expires_at) VALUES (?, ?)",
                (
                    self._token_hash(token),
                    (now + timedelta(minutes=10)).isoformat(),
                ),
            )
        return token

    def consume_login_token(
        self,
        cookie_token: object,
        submitted_token: object,
    ) -> bool:
        if (
            not isinstance(cookie_token, str)
            or not isinstance(submitted_token, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", cookie_token)
            or not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", submitted_token)
            or not hmac.compare_digest(cookie_token, submitted_token)
        ):
            return False
        token_hash = self._token_hash(cookie_token)
        now = datetime.now(UTC).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT expires_at FROM web_login_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            connection.execute(
                "DELETE FROM web_login_tokens WHERE token_hash = ?",
                (token_hash,),
            )
            return (
                row is not None
                and datetime.fromisoformat(row["expires_at"]).isoformat() > now
            )

    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("ascii")).hexdigest()

    def _verify_password(self, password_hash: str, password: str) -> bool:
        try:
            return self.hasher.verify(password_hash, password)
        except (VerificationError, VerifyMismatchError, ValueError):
            return False

    def login(
        self,
        username: object,
        password: object,
    ) -> tuple[str, str, dict[str, object]] | None:
        if not isinstance(password, str) or len(password) > 1024:
            return None
        normalized = (
            username.strip().lower()
            if isinstance(username, str) and len(username) <= 64
            else ""
        )
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT id, username, display_name, password_hash, role,
                       courier_id, is_active, failed_attempts, locked_until
                FROM web_users WHERE username = ?
                """,
                (normalized,),
            ).fetchone()

        if row is None:
            self._verify_password(self._dummy_hash, password)
            return None

        now = datetime.now(UTC)
        locked_until = (
            datetime.fromisoformat(row["locked_until"])
            if row["locked_until"]
            else None
        )
        password_valid = self._verify_password(row["password_hash"], password)
        if (
            not row["is_active"]
            or (locked_until is not None and locked_until > now)
            or not password_valid
        ):
            if row["is_active"] and (
                locked_until is None or locked_until <= now
            ):
                with self._connection() as connection:
                    connection.execute(
                        """
                        UPDATE web_users
                        SET failed_attempts = failed_attempts + 1,
                            locked_until = CASE
                                WHEN failed_attempts + 1 >= ? THEN ?
                                ELSE NULL
                            END
                        WHERE id = ? AND is_active = 1
                          AND (locked_until IS NULL OR locked_until <= ?)
                        """,
                        (
                            MAX_FAILED_LOGINS,
                            (now + LOGIN_LOCKOUT).isoformat(),
                            row["id"],
                            now.isoformat(),
                        ),
                    )
            return None

        session_token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        expires_at = (now + SESSION_LIFETIME).isoformat()
        safe_user = {
            "id": int(row["id"]),
            "username": row["username"],
            "display_name": row["display_name"],
            "role": row["role"],
            "courier_id": row["courier_id"],
        }
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                """
                SELECT password_hash, is_active, locked_until
                FROM web_users WHERE id = ?
                """,
                (row["id"],),
            ).fetchone()
            if (
                current is None
                or not current["is_active"]
                or current["password_hash"] != row["password_hash"]
                or (
                    current["locked_until"]
                    and datetime.fromisoformat(current["locked_until"]) > now
                )
            ):
                return None
            connection.execute(
                """
                UPDATE web_users
                SET failed_attempts = 0, locked_until = ?, last_login_at = ?
                WHERE id = ?
                """,
                (None, now.isoformat(), row["id"]),
            )
            connection.execute(
                """
                INSERT INTO web_sessions (
                    token_hash, csrf_hash, user_id, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    self._token_hash(session_token),
                    self._token_hash(csrf_token),
                    row["id"],
                    now.isoformat(),
                    expires_at,
                ),
            )
        return session_token, csrf_token, safe_user

    def load_session(self, session_token: str | None) -> dict[str, object] | None:
        if not isinstance(session_token, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{20,128}", session_token
        ):
            return None
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT s.token_hash, s.csrf_hash, s.expires_at,
                       u.id, u.username, u.display_name, u.role,
                       u.courier_id, u.is_active
                FROM web_sessions AS s
                JOIN web_users AS u ON u.id = s.user_id
                WHERE s.token_hash = ?
                """,
                (self._token_hash(session_token),),
            ).fetchone()
            if row is None:
                return None
            if (
                not row["is_active"]
                or datetime.fromisoformat(row["expires_at"]) <= datetime.now(UTC)
            ):
                connection.execute(
                    "DELETE FROM web_sessions WHERE token_hash = ?",
                    (row["token_hash"],),
                )
                return None
        return {
            "csrf_hash": row["csrf_hash"],
            "user": {
                "id": int(row["id"]),
                "username": row["username"],
                "display_name": row["display_name"],
                "role": row["role"],
                "courier_id": row["courier_id"],
            },
        }

    def csrf_is_valid(self, session: dict[str, object], token: object) -> bool:
        if not isinstance(token, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{20,128}", token
        ):
            return False
        return hmac.compare_digest(
            str(session["csrf_hash"]),
            self._token_hash(token),
        )

    def logout(self, session_token: str | None) -> None:
        if not isinstance(session_token, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{20,128}", session_token
        ):
            return
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM web_sessions WHERE token_hash = ?",
                (self._token_hash(session_token),),
            )

    def set_user_active(
        self,
        user_id: int,
        is_active: object,
        *,
        actor_id: int,
    ) -> None:
        if not isinstance(is_active, bool):
            raise ValueError("Статус пользователя должен быть true или false.")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT id, role, courier_id, is_active
                FROM web_users WHERE id = ?
                """,
                (user_id,),
            ).fetchone()
            if row is None:
                raise LookupError("Пользователь не найден.")
            if not is_active and user_id == actor_id:
                raise ValueError("Нельзя отключить собственную учётную запись.")
            if is_active and row["role"] == "courier":
                courier = connection.execute(
                    """
                    SELECT 1 FROM couriers WHERE id = ? AND is_active = 1
                    """,
                    (row["courier_id"],),
                ).fetchone()
                if courier is None:
                    raise ValueError(
                        "Сначала восстановите профиль курьера."
                    )
            if not is_active and row["role"] == "admin" and row["is_active"]:
                active_admins = connection.execute(
                    """
                    SELECT COUNT(*) FROM web_users
                    WHERE role = 'admin' AND is_active = 1
                    """
                ).fetchone()[0]
                if active_admins <= 1:
                    raise ValueError(
                        "Нельзя отключить последнюю активную учётную запись admin."
                    )
            connection.execute(
                "UPDATE web_users SET is_active = ? WHERE id = ?",
                (int(is_active), user_id),
            )
            if not is_active:
                connection.execute(
                    "DELETE FROM web_push_subscriptions WHERE user_id = ?",
                    (user_id,),
                )
                connection.execute(
                    "DELETE FROM web_sessions WHERE user_id = ?",
                    (user_id,),
                )

    def deactivate_courier_accounts(self, courier_id: int) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                DELETE FROM web_push_subscriptions
                WHERE user_id IN (
                    SELECT id FROM web_users
                    WHERE role = 'courier' AND courier_id = ?
                )
                """,
                (courier_id,),
            )
            connection.execute(
                """
                DELETE FROM web_sessions
                WHERE user_id IN (
                    SELECT id FROM web_users
                    WHERE role = 'courier' AND courier_id = ?
                )
                """,
                (courier_id,),
            )
            connection.execute(
                """
                UPDATE web_users SET is_active = 0
                WHERE role = 'courier' AND courier_id = ?
                """,
                (courier_id,),
            )

    def delete_courier_accounts(self, courier_id: int) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM web_users WHERE role = 'courier' AND courier_id = ?",
                (courier_id,),
            )

    def create_notification(
        self,
        user_id: int,
        title: str,
        body: str,
        *,
        order_id: int | None = None,
    ) -> int:
        if (
            isinstance(user_id, bool)
            or not isinstance(user_id, int)
            or user_id <= 0
            or not isinstance(title, str)
            or not title.strip()
            or len(title) > 160
            or not isinstance(body, str)
            or not body.strip()
            or len(body) > 500
        ):
            raise ValueError("Некорректное уведомление.")
        now = datetime.now(UTC).isoformat()
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM web_notifications WHERE created_at < ?",
                ((datetime.now(UTC) - timedelta(days=180)).isoformat(),),
            )
            cursor = connection.execute(
                """
                INSERT INTO web_notifications (
                    user_id, order_id, title, body, created_at
                )
                SELECT id, ?, ?, ?, ?
                FROM web_users WHERE id = ? AND is_active = 1
                """,
                (order_id, title.strip(), body.strip(), now, user_id),
            )
            if cursor.rowcount == 0:
                raise LookupError("Активная учётная запись не найдена.")
            return int(cursor.lastrowid)

    def list_notifications(
        self,
        user_id: int,
        *,
        limit: int = 20,
    ) -> list[dict[str, object]]:
        if (
            isinstance(user_id, bool)
            or not isinstance(user_id, int)
            or user_id <= 0
            or isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 100
        ):
            raise ValueError("Некорректный запрос уведомлений.")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, order_id, title, body, created_at, read_at
                FROM web_notifications
                WHERE user_id = ?
                ORDER BY id DESC LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_notification_read(self, notification_id: int, user_id: int) -> None:
        if (
            isinstance(notification_id, bool)
            or not isinstance(notification_id, int)
            or notification_id <= 0
            or isinstance(user_id, bool)
            or not isinstance(user_id, int)
            or user_id <= 0
        ):
            raise ValueError("Некорректный идентификатор уведомления.")
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE web_notifications SET read_at = ?
                WHERE id = ? AND user_id = ? AND read_at IS NULL
                """,
                (
                    datetime.now(UTC).isoformat(),
                    notification_id,
                    user_id,
                ),
            )
            if cursor.rowcount == 0:
                exists = connection.execute(
                    """
                    SELECT 1 FROM web_notifications
                    WHERE id = ? AND user_id = ?
                    """,
                    (notification_id, user_id),
                ).fetchone()
                if exists is None:
                    raise LookupError("Уведомление не найдено.")

    def unread_notification_count(self, user_id: int) -> int:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS count FROM web_notifications
                WHERE user_id = ? AND read_at IS NULL
                """,
                (user_id,),
            ).fetchone()
        return int(row["count"])

    def save_push_subscription(
        self,
        user_id: int,
        subscription: object,
    ) -> None:
        if (
            isinstance(user_id, bool)
            or not isinstance(user_id, int)
            or user_id <= 0
        ):
            raise ValueError("Некорректная учётная запись.")
        normalized = validate_push_subscription(subscription)
        if self.data_cipher is None:
            raise RuntimeError("Защита push-подписок не настроена.")
        now = datetime.now(UTC).isoformat()
        endpoint = str(normalized["endpoint"])
        p256dh = str(normalized["p256dh"])
        auth = str(normalized["auth"])
        with self._connection() as connection:
            user = connection.execute(
                "SELECT 1 FROM web_users WHERE id = ? AND is_active = 1",
                (user_id,),
            ).fetchone()
            if user is None:
                raise LookupError("Активная учётная запись не найдена.")
            connection.execute(
                """
                INSERT INTO web_push_subscriptions (
                    user_id, endpoint_lookup, endpoint, p256dh, auth,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(endpoint_lookup) DO UPDATE SET
                    user_id = excluded.user_id,
                    endpoint = excluded.endpoint,
                    p256dh = excluded.p256dh,
                    auth = excluded.auth,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    self.data_cipher.lookup("web_push.endpoint", endpoint),
                    self.data_cipher.encrypt("web_push.endpoint", endpoint),
                    self.data_cipher.encrypt("web_push.p256dh", p256dh),
                    self.data_cipher.encrypt("web_push.auth", auth),
                    now,
                    now,
                ),
            )

    def list_push_subscriptions(
        self,
        user_id: int,
    ) -> list[dict[str, object]]:
        if self.data_cipher is None:
            raise RuntimeError("Защита push-подписок не настроена.")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, endpoint, p256dh, auth
                FROM web_push_subscriptions
                WHERE user_id = ?
                """,
                (user_id,),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "endpoint": self.data_cipher.decrypt(
                    "web_push.endpoint", row["endpoint"]
                ),
                "p256dh": self.data_cipher.decrypt(
                    "web_push.p256dh", row["p256dh"]
                ),
                "auth": self.data_cipher.decrypt(
                    "web_push.auth", row["auth"]
                ),
            }
            for row in rows
        ]

    def remove_push_subscription(
        self,
        user_id: int,
        endpoint: object,
    ) -> None:
        normalized_endpoint = validate_push_endpoint(endpoint)
        if self.data_cipher is None:
            raise RuntimeError("Защита push-подписок не настроена.")
        with self._connection() as connection:
            connection.execute(
                """
                DELETE FROM web_push_subscriptions
                WHERE user_id = ? AND endpoint_lookup = ?
                """,
                (
                    user_id,
                    self.data_cipher.lookup(
                        "web_push.endpoint", normalized_endpoint
                    ),
                ),
            )

    def has_push_subscription(
        self,
        user_id: int,
        endpoint: object,
    ) -> bool:
        normalized_endpoint = validate_push_endpoint(endpoint)
        if self.data_cipher is None:
            raise RuntimeError("Защита push-подписок не настроена.")
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM web_push_subscriptions
                WHERE user_id = ? AND endpoint_lookup = ?
                """,
                (
                    user_id,
                    self.data_cipher.lookup(
                        "web_push.endpoint", normalized_endpoint
                    ),
                ),
            ).fetchone()
        return row is not None

    def delete_push_subscription(self, subscription_id: int) -> None:
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM web_push_subscriptions WHERE id = ?",
                (subscription_id,),
            )
