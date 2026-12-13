import json
import math
import os
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from Module.data_protection import (
    ENCRYPTED_VALUE_PREFIX,
    DataProtectionError,
    PersonalDataCipher,
    PlaintextDataCipher,
)
from Module.zone_geometry import point_in_polygon, validate_polygon

DATABASE_PATH = Path(
    os.environ.get(
        "TRAVA_DATABASE_PATH",
        Path(__file__).resolve().parent / "data" / "orders.sqlite3",
    )
).expanduser()


class OrderStore:
    def __init__(
        self,
        database_path: str | Path = DATABASE_PATH,
        *,
        passphrase: str | None = None,
    ):
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        encryption_record = self._read_encryption_record()
        if encryption_record is not None:
            if not passphrase:
                raise DataProtectionError(
                    "Эта база зашифрована. Откройте её с исходным "
                    "passphrase или используйте новую пустую базу."
                )
            self._needs_data_migration = False
            self.data_cipher_salt = encryption_record[0]
            self.data_cipher = PersonalDataCipher(
                passphrase, self.data_cipher_salt
            )
            self.data_cipher.verify(encryption_record[1])
        elif passphrase:
            self._needs_data_migration = True
            self.data_cipher_salt = PersonalDataCipher.new_salt()
            self.data_cipher = PersonalDataCipher(
                passphrase, self.data_cipher_salt
            )
        else:
            self._needs_data_migration = False
            self.data_cipher_salt = None
            self.data_cipher = PlaintextDataCipher()
        self._initialize()

    @staticmethod
    def has_encryption_metadata(
        database_path: str | Path = DATABASE_PATH,
    ) -> bool:
        path = Path(database_path)
        if not path.exists() or path.stat().st_size == 0:
            return False
        with closing(sqlite3.connect(path)) as connection:
            record = connection.execute(
                """
                SELECT 1
                FROM personal_data_protection
                WHERE id = 1
                """
            ).fetchone() if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'personal_data_protection'"
            ).fetchone() else None
        return record is not None

    def _read_encryption_record(self) -> tuple[bytes, str] | None:
        if not self.database_path.exists() or self.database_path.stat().st_size == 0:
            return None
        with closing(sqlite3.connect(self.database_path)) as connection:
            table = connection.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'personal_data_protection'
                """
            ).fetchone()
            if table is None:
                return None
            record = connection.execute(
                """
                SELECT salt, verifier
                FROM personal_data_protection
                WHERE id = 1
                """
            ).fetchone()
        if record is None:
            return None
        if not isinstance(record[0], bytes):
            raise DataProtectionError(
                "Не найдены параметры шифрования базы. "
                "Не удаляйте файлы базы и обратитесь к администратору."
            )
        if not isinstance(record[1], str):
            raise DataProtectionError("Повреждена проверка ключа базы данных.")
        return record[0], record[1]

    def _connect(self):
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA secure_delete = ON")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self):
        with self._connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS couriers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    phone TEXT NOT NULL UNIQUE,
                    is_active INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS delivery_zones (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    geometry TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS courier_zone_assignments (
                    courier_id INTEGER NOT NULL
                        REFERENCES couriers(id) ON DELETE CASCADE,
                    zone_id INTEGER NOT NULL
                        REFERENCES delivery_zones(id) ON DELETE CASCADE,
                    PRIMARY KEY (courier_id, zone_id)
                );

                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_no TEXT UNIQUE,
                    recipient TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    street_address TEXT NOT NULL,
                    floor TEXT NOT NULL DEFAULT '',
                    apartment TEXT NOT NULL DEFAULT '',
                    intercom TEXT NOT NULL DEFAULT '',
                    order_date TEXT NOT NULL,
                    delivery_time TEXT NOT NULL DEFAULT '',
                    delivery_time_end TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'Новый',
                    comment TEXT NOT NULL DEFAULT '',
                    courier_id INTEGER REFERENCES couriers(id) ON DELETE SET NULL,
                    zone_id INTEGER REFERENCES delivery_zones(id) ON DELETE SET NULL,
                    zone_source TEXT,
                    zone_detection_status TEXT NOT NULL DEFAULT 'unavailable',
                    latitude REAL,
                    longitude REAL,
                    delivered_at TEXT,
                    completed_at TEXT,
                    delivery_fee_kopecks INTEGER,
                    is_paid INTEGER NOT NULL DEFAULT 0,
                    paid_at TEXT,
                    personal_data_purged_at TEXT
                );

                CREATE TABLE IF NOT EXISTS personal_data_protection (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    salt BLOB NOT NULL,
                    verifier TEXT NOT NULL
                );

                """
            )
            order_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(orders)")
            }
            for name, declaration in (
                ("zone_id", "INTEGER REFERENCES delivery_zones(id) ON DELETE SET NULL"),
                ("delivery_time_end", "TEXT NOT NULL DEFAULT ''"),
                ("zone_source", "TEXT"),
                (
                    "zone_detection_status",
                    "TEXT NOT NULL DEFAULT 'unavailable'",
                ),
                ("latitude", "REAL"),
                ("longitude", "REAL"),
                ("delivered_at", "TEXT"),
                ("completed_at", "TEXT"),
                ("delivery_fee_kopecks", "INTEGER"),
                ("is_paid", "INTEGER NOT NULL DEFAULT 0"),
                ("paid_at", "TEXT"),
                ("personal_data_purged_at", "TEXT"),
            ):
                if name not in order_columns:
                    connection.execute(
                        f"ALTER TABLE orders ADD COLUMN {name} {declaration}"
                    )

            courier_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(couriers)")
            }
            for name, declaration in (
                ("is_active", "INTEGER NOT NULL DEFAULT 1"),
                ("phone_lookup", "TEXT"),
                ("archived_at", "TEXT"),
                ("personal_data_purged_at", "TEXT"),
            ):
                if name not in courier_columns:
                    connection.execute(
                        f"ALTER TABLE couriers ADD COLUMN {name} {declaration}"
                    )
            connection.execute(
                """
                UPDATE couriers
                SET archived_at = ?
                WHERE is_active = 0 AND archived_at IS NULL
                """,
                (datetime.now(UTC).isoformat(),),
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_couriers_phone_lookup
                ON couriers (phone_lookup)
                WHERE phone_lookup IS NOT NULL
                """
            )
            connection.execute(
                """
                UPDATE orders
                SET status = 'Взят курьером'
                WHERE courier_id IS NOT NULL AND status IN ('Новый', 'Назначен')
                """
            )
            connection.execute(
                """
                UPDATE orders
                SET completed_at = ?
                WHERE completed_at IS NULL
                  AND status IN (
                      'Доставлен', 'Доставлено', 'delivered', 'Delivered',
                      'DELIVERED', 'Отменен', 'Отменён', 'отменен', 'отменён',
                      'ОТМЕНЕН', 'ОТМЕНЁН', 'Cancelled', 'Canceled',
                      'CANCELLED', 'CANCELED', 'cancelled', 'canceled'
                  )
                """,
                (datetime.now(UTC).isoformat(),),
            )
        if self._needs_data_migration:
            self._encrypt_existing_personal_data()
        self.purge_expired_personal_data()

    def _encrypt_existing_personal_data(self) -> None:
        courier_fields = (
            "name",
            "phone",
        )
        order_fields = (
            "recipient",
            "phone",
            "street_address",
            "floor",
            "apartment",
            "intercom",
            "comment",
            "latitude",
            "longitude",
        )
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = DELETE")
            connection.execute("BEGIN IMMEDIATE")
            for row in connection.execute(
                "SELECT id, " + ", ".join(courier_fields) + " FROM couriers"
            ).fetchall():
                values = {}
                for field in courier_fields:
                    value = row[field]
                    if value is not None and str(value).startswith(
                        ENCRYPTED_VALUE_PREFIX
                    ):
                        raise DataProtectionError(
                            "Обнаружены зашифрованные данные без параметров "
                            "шифрования. Миграция остановлена без изменений."
                        )
                    values[field] = self.data_cipher.encrypt(
                        f"couriers.{field}", value
                    )
                connection.execute(
                    """
                    UPDATE couriers
                    SET name = ?, phone = ?, phone_lookup = ?
                    WHERE id = ?
                    """,
                    (
                        values["name"],
                        values["phone"],
                        self.data_cipher.lookup("courier.phone", row["phone"]),
                        row["id"],
                    ),
                )

            for row in connection.execute(
                "SELECT id, " + ", ".join(order_fields) + " FROM orders"
            ).fetchall():
                values = {}
                for field in order_fields:
                    value = row[field]
                    if value is not None and str(value).startswith(
                        ENCRYPTED_VALUE_PREFIX
                    ):
                        raise DataProtectionError(
                            "Обнаружены зашифрованные данные без параметров "
                            "шифрования. Миграция остановлена без изменений."
                        )
                    values[field] = self.data_cipher.encrypt(
                        f"orders.{field}", value
                    )
                connection.execute(
                    """
                    UPDATE orders
                    SET recipient = ?, phone = ?, street_address = ?,
                        floor = ?, apartment = ?, intercom = ?, comment = ?,
                        latitude = ?, longitude = ?
                    WHERE id = ?
                    """,
                    (
                        values["recipient"],
                        values["phone"],
                        values["street_address"],
                        values["floor"],
                        values["apartment"],
                        values["intercom"],
                        values["comment"],
                        values["latitude"],
                        values["longitude"],
                        row["id"],
                    ),
                )

            connection.execute(
                """
                INSERT INTO personal_data_protection (id, salt, verifier)
                VALUES (1, ?, ?)
                """,
                (
                    self.data_cipher_salt,
                    self.data_cipher.make_verifier(),
                ),
            )

        with self._connection() as connection:
            connection.execute("VACUUM")
        self._needs_data_migration = False

    def _encrypt(self, context: str, value: object) -> str | None:
        return self.data_cipher.encrypt(context, value)

    def _decrypt(self, context: str, value: object) -> str | None:
        return self.data_cipher.decrypt(context, value)

    def _courier_lookup(self, field: str, value: object) -> str | None:
        if field != "phone":
            raise ValueError(f"Неизвестное поле курьера: {field}")
        return self.data_cipher.lookup("courier.phone", value)

    def _decode_order_row(self, row) -> dict[str, object]:
        result = dict(row)
        for field in (
            "recipient",
            "phone",
            "street_address",
            "floor",
            "apartment",
            "intercom",
            "comment",
            "latitude",
            "longitude",
        ):
            if field in result:
                value = self._decrypt(f"orders.{field}", result[field])
                if field in {"latitude", "longitude"}:
                    result[field] = float(value) if value is not None else None
                else:
                    result[field] = value
        for field, column in (("courier_name", "name"), ("courier_phone", "phone")):
            if field in result:
                result[field] = self._decrypt(
                    f"couriers.{column}", result[field]
                )
        return result

    def _decode_courier_row(self, row) -> dict[str, object]:
        result = dict(row)
        for field in ("name", "phone"):
            if field in result:
                result[field] = self._decrypt(
                    f"couriers.{field}", result[field]
                )
        return result

    def purge_expired_personal_data(self, retention_days: int = 90) -> dict[str, int]:
        if (
            isinstance(retention_days, bool)
            or not isinstance(retention_days, int)
            or retention_days < 1
        ):
            raise ValueError("Срок хранения должен быть положительным числом дней.")

        now = datetime.now(UTC)
        cutoff = (now - timedelta(days=retention_days)).isoformat()
        purged_at = now.isoformat()
        blank_order_fields = {
            field: self._encrypt(f"orders.{field}", "")
            for field in (
                "recipient",
                "phone",
                "street_address",
                "floor",
                "apartment",
                "intercom",
                "comment",
            )
        }
        deleted_courier_rows = 0
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            deleted_orders = connection.execute(
                """
                UPDATE orders
                SET recipient = ?, phone = ?, street_address = ?, floor = ?,
                    apartment = ?, intercom = ?, comment = ?,
                    latitude = NULL, longitude = NULL,
                    personal_data_purged_at = ?
                WHERE status IN (
                    'Доставлен', 'Доставлено', 'delivered', 'Delivered',
                    'DELIVERED', 'Отменен', 'Отменён', 'отменен', 'отменён',
                    'ОТМЕНЕН', 'ОТМЕНЁН', 'Cancelled', 'Canceled',
                    'CANCELLED', 'CANCELED', 'cancelled', 'canceled'
                )
                  AND COALESCE(
                      julianday(completed_at),
                      julianday(order_date)
                  ) <= julianday(?)
                  AND personal_data_purged_at IS NULL
                """,
                (
                    blank_order_fields["recipient"],
                    blank_order_fields["phone"],
                    blank_order_fields["street_address"],
                    blank_order_fields["floor"],
                    blank_order_fields["apartment"],
                    blank_order_fields["intercom"],
                    blank_order_fields["comment"],
                    purged_at,
                    cutoff,
                ),
            ).rowcount

            archived_couriers = connection.execute(
                """
                SELECT id
                FROM couriers
                WHERE is_active = 0
                  AND archived_at IS NOT NULL
                  AND julianday(archived_at) <= julianday(?)
                  AND personal_data_purged_at IS NULL
                """,
                (cutoff,),
            ).fetchall()
            for courier in archived_couriers:
                courier_id = int(courier["id"])
                connection.execute(
                    """
                    UPDATE couriers
                    SET name = ?, phone = ?, phone_lookup = NULL,
                        personal_data_purged_at = ?
                    WHERE id = ?
                    """,
                    (
                        self._encrypt("couriers.name", "Данные удалены"),
                        self._encrypt("couriers.phone", ""),
                        purged_at,
                        courier_id,
                    ),
                )
                deleted_courier_rows += 1

        return {
            "orders": deleted_orders,
            "couriers": deleted_courier_rows,
        }

    def create_order(
        self,
        *,
        recipient: str,
        phone: str,
        street_address: str,
        floor: str = "",
        apartment: str = "",
        intercom: str = "",
        order_date: date | str,
        delivery_time: str = "",
        delivery_time_end: str = "",
        comment: str = "",
        zone_id: int | None = None,
        zone_source: str | None = None,
        zone_detection_status: str = "unavailable",
        latitude: float | None = None,
        longitude: float | None = None,
    ) -> int:
        recipient = recipient.strip()
        phone = phone.strip()
        street_address = street_address.strip()
        delivery_time = delivery_time.strip()
        delivery_time_end = delivery_time_end.strip()
        if not recipient or not phone or not street_address:
            raise ValueError("Заполните имя получателя, телефон и адрес.")
        if delivery_time_end and not delivery_time:
            raise ValueError("Укажите начало промежутка доставки.")
        for value in (delivery_time, delivery_time_end):
            if value:
                try:
                    datetime.strptime(value, "%H:%M")
                except ValueError as error:
                    raise ValueError(
                        "Время доставки укажите в формате ЧЧ:ММ."
                    ) from error
        if (
            delivery_time
            and delivery_time_end
            and datetime.strptime(delivery_time_end, "%H:%M").time()
            < datetime.strptime(delivery_time, "%H:%M").time()
        ):
            raise ValueError("Время окончания не может быть раньше начала.")

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if zone_id is not None and connection.execute(
                "SELECT 1 FROM delivery_zones WHERE id = ? AND is_active = 1",
                (zone_id,),
            ).fetchone() is None:
                raise ValueError("Зона не найдена или уже не активна.")
            cursor = connection.execute(
                """
                INSERT INTO orders (
                    recipient, phone, street_address, floor, apartment, intercom,
                    order_date, delivery_time, delivery_time_end, comment,
                    zone_id, zone_source, zone_detection_status, latitude,
                    longitude
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self._encrypt("orders.recipient", recipient),
                    self._encrypt("orders.phone", phone),
                    self._encrypt("orders.street_address", street_address),
                    self._encrypt("orders.floor", floor.strip()),
                    self._encrypt("orders.apartment", apartment.strip()),
                    self._encrypt("orders.intercom", intercom.strip()),
                    order_date.isoformat() if isinstance(order_date, date) else order_date,
                    delivery_time,
                    delivery_time_end,
                    self._encrypt("orders.comment", comment.strip()),
                    zone_id,
                    zone_source,
                    zone_detection_status,
                    self._encrypt("orders.latitude", latitude),
                    self._encrypt("orders.longitude", longitude),
                ),
            )
            order_id = cursor.lastrowid
            connection.execute(
                "UPDATE orders SET order_no = ? WHERE id = ?",
                (f"ORD-{order_id:06d}", order_id),
            )
        return order_id

    def list_orders(self, order_date: date | str) -> list[dict[str, object]]:
        requested_date = (
            order_date.isoformat() if isinstance(order_date, date) else order_date
        )
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT o.id, o.order_no, o.recipient, o.phone, o.street_address,
                       o.floor, o.apartment, o.intercom, o.order_date,
                       o.delivery_time, o.delivery_time_end, o.status,
                       o.comment, o.zone_id,
                       o.zone_source, o.zone_detection_status, o.latitude,
                       o.longitude, c.name AS courier_name,
                       c.phone AS courier_phone, z.name AS zone_name
                FROM orders AS o
                LEFT JOIN couriers AS c ON c.id = o.courier_id
                LEFT JOIN delivery_zones AS z ON z.id = o.zone_id
                WHERE o.order_date = ?
                  AND o.status NOT IN (
                      'delivered', 'Delivered', 'DELIVERED',
                      'доставлен', 'Доставлен', 'ДОСТАВЛЕН',
                      'доставлено', 'Доставлено', 'ДОСТАВЛЕНО'
                  )
                ORDER BY CASE WHEN o.delivery_time = '' THEN 1 ELSE 0 END,
                         o.delivery_time, o.id
                """,
                (requested_date,),
            ).fetchall()
        return [self._decode_order_row(row) for row in rows]

    def list_orders_for_courier(
        self,
        courier_id: int,
        order_date: date | str,
    ) -> list[dict[str, object]]:
        if (
            isinstance(courier_id, bool)
            or not isinstance(courier_id, int)
            or courier_id <= 0
        ):
            raise ValueError("Некорректный курьер.")
        requested_date = (
            order_date.isoformat() if isinstance(order_date, date) else order_date
        )
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT o.id, o.order_no, o.recipient, o.phone, o.street_address,
                       o.floor, o.apartment, o.intercom, o.order_date,
                       o.delivery_time, o.delivery_time_end, o.status,
                       o.comment, o.courier_id, o.zone_id,
                       o.zone_source, o.zone_detection_status, o.latitude,
                       o.longitude, c.name AS courier_name,
                       c.phone AS courier_phone, z.name AS zone_name
                FROM orders AS o
                JOIN couriers AS c
                    ON c.id = o.courier_id AND c.is_active = 1
                LEFT JOIN delivery_zones AS z ON z.id = o.zone_id
                WHERE o.courier_id = ? AND o.order_date = ?
                  AND o.status NOT IN (
                      'delivered', 'Delivered', 'DELIVERED',
                      'доставлен', 'Доставлен', 'ДОСТАВЛЕН',
                      'доставлено', 'Доставлено', 'ДОСТАВЛЕНО'
                  )
                ORDER BY CASE WHEN o.delivery_time = '' THEN 1 ELSE 0 END,
                         o.delivery_time, o.id
                """,
                (courier_id, requested_date),
            ).fetchall()
        return [self._decode_order_row(row) for row in rows]

    def get_order_counts(self, order_date: date | str) -> dict[str, int]:
        requested_date = (
            order_date.isoformat() if isinstance(order_date, date) else order_date
        )
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS total,
                       COUNT(
                           CASE
                               WHEN status IN (
                                   'delivered', 'Delivered', 'DELIVERED',
                                   'доставлен', 'Доставлен', 'ДОСТАВЛЕН',
                                   'доставлено', 'Доставлено', 'ДОСТАВЛЕНО'
                               )
                               THEN 1
                           END
                       ) AS delivered
                FROM orders
                WHERE order_date = ?
                """,
                (requested_date,),
            ).fetchone()
        return {
            "total": int(row["total"]),
            "delivered": int(row["delivered"]),
        }

    def list_unassigned_orders(
        self,
        today: date | None = None,
    ) -> list[dict[str, object]]:
        requested_date = (today or date.today()).isoformat()
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT o.id, o.order_no, o.recipient, o.phone, o.street_address,
                       o.floor, o.apartment, o.intercom, o.order_date,
                       o.delivery_time, o.delivery_time_end, o.comment,
                       o.status, o.zone_id, o.latitude, o.longitude,
                       z.name AS zone_name
                FROM orders AS o
                LEFT JOIN delivery_zones AS z ON z.id = o.zone_id
                WHERE o.courier_id IS NULL
                  AND o.order_date >= ?
                  AND o.status NOT IN (
                      'delivered', 'Delivered', 'DELIVERED',
                      'доставлен', 'Доставлен', 'ДОСТАВЛЕН',
                      'доставлено', 'Доставлено', 'ДОСТАВЛЕНО',
                      'cancelled', 'Cancelled', 'CANCELLED',
                      'canceled', 'Canceled', 'CANCELED',
                      'отменен', 'Отменен', 'ОТМЕНЕН',
                      'отменён', 'Отменён', 'ОТМЕНЁН'
                  )
                ORDER BY o.order_date, o.delivery_time, o.id
                """,
                (requested_date,),
            ).fetchall()
        return [self._decode_order_row(row) for row in rows]

    def get_order(self, order_id: int) -> dict[str, object] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT o.*, c.name AS courier_name, c.phone AS courier_phone,
                       z.name AS zone_name
                FROM orders AS o
                LEFT JOIN couriers AS c ON c.id = o.courier_id
                LEFT JOIN delivery_zones AS z ON z.id = o.zone_id
                WHERE o.id = ?
                """,
                (order_id,),
            ).fetchone()
        return self._decode_order_row(row) if row is not None else None

    def get_order_for_courier(
        self,
        order_id: int,
        courier_id: int,
    ) -> dict[str, object] | None:
        if (
            isinstance(order_id, bool)
            or not isinstance(order_id, int)
            or order_id <= 0
            or isinstance(courier_id, bool)
            or not isinstance(courier_id, int)
            or courier_id <= 0
        ):
            raise ValueError("Некорректный заказ или курьер.")
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT o.*, c.name AS courier_name, c.phone AS courier_phone,
                       z.name AS zone_name
                FROM orders AS o
                JOIN couriers AS c
                    ON c.id = o.courier_id AND c.is_active = 1
                LEFT JOIN delivery_zones AS z ON z.id = o.zone_id
                WHERE o.id = ? AND o.courier_id = ?
                """,
                (order_id, courier_id),
            ).fetchone()
        return self._decode_order_row(row) if row is not None else None

    def delete_order(self, order_id: int) -> None:
        if (
            isinstance(order_id, bool)
            or not isinstance(order_id, int)
            or order_id <= 0
        ):
            raise ValueError("Некорректный заказ.")

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "DELETE FROM orders WHERE id = ?",
                (order_id,),
            )
            if cursor.rowcount == 0:
                raise LookupError("Заказ не найден.")

    def update_order(
        self,
        order_id: int,
        *,
        recipient: str,
        phone: str,
        street_address: str,
        floor: str,
        apartment: str,
        intercom: str,
        order_date: date | str,
        delivery_time: str,
        delivery_time_end: str,
        comment: str,
        courier_phone: str | None,
        zone_id: int | None,
    ) -> bool:
        recipient = recipient.strip()
        phone = phone.strip()
        street_address = street_address.strip()
        floor = floor.strip()
        apartment = apartment.strip()
        intercom = intercom.strip()
        delivery_time = delivery_time.strip()
        delivery_time_end = delivery_time_end.strip()
        comment = comment.strip()
        if not recipient or not phone or not street_address:
            raise ValueError("Заполните имя получателя, телефон и адрес.")
        if delivery_time_end and not delivery_time:
            raise ValueError("Укажите начало промежутка доставки.")
        for value in (delivery_time, delivery_time_end):
            if value:
                try:
                    datetime.strptime(value, "%H:%M")
                except ValueError as error:
                    raise ValueError(
                        "Время доставки укажите в формате ЧЧ:ММ."
                    ) from error
        if (
            delivery_time
            and delivery_time_end
            and datetime.strptime(delivery_time_end, "%H:%M").time()
            < datetime.strptime(delivery_time, "%H:%M").time()
        ):
            raise ValueError("Время окончания не может быть раньше начала.")
        try:
            if isinstance(order_date, datetime):
                order_date = order_date.date()
            if isinstance(order_date, date):
                normalized_order_date = order_date.isoformat()
            else:
                date_value = str(order_date).strip()
                try:
                    normalized_order_date = date.fromisoformat(date_value).isoformat()
                except ValueError:
                    normalized_order_date = datetime.strptime(
                        date_value,
                        "%d.%m.%Y",
                    ).date().isoformat()
        except (TypeError, ValueError) as error:
            raise ValueError("Некорректная дата доставки.") from error

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            order = connection.execute(
                """
                SELECT courier_id, zone_id, status, zone_source,
                       zone_detection_status, street_address, latitude, longitude,
                       personal_data_purged_at
                FROM orders WHERE id = ?
                """,
                (order_id,),
            ).fetchone()
            if order is None:
                raise LookupError("Заказ не найден.")
            if order["personal_data_purged_at"] is not None:
                raise ValueError(
                    "Персональные данные заказа удалены по сроку хранения; "
                    "изменить эту запись нельзя."
                )

            courier_id = None
            if courier_phone is not None:
                courier = connection.execute(
                    "SELECT id, is_active FROM couriers WHERE phone_lookup = ?",
                    (self._courier_lookup("phone", courier_phone.strip()),),
                ).fetchone()
                if courier is None:
                    raise ValueError("Курьер с таким номером не найден.")
                if (
                    not courier["is_active"]
                    and order["courier_id"] != courier["id"]
                ):
                    raise ValueError("Нельзя назначить курьера из архива.")
                courier_id = courier["id"]

            courier_changed = order["courier_id"] != courier_id
            zone_changed = order["zone_id"] != zone_id
            if zone_changed and zone_id is not None and connection.execute(
                "SELECT 1 FROM delivery_zones WHERE id = ? AND is_active = 1",
                (zone_id,),
            ).fetchone() is None:
                raise ValueError("Зона не найдена или уже не активна.")
            if order["status"] == "Доставлен" and courier_changed:
                raise ValueError("Нельзя изменить курьера у доставленного заказа.")

            status = order["status"]
            if courier_changed:
                status = "Взят курьером" if courier_id is not None else "Новый"
            original_address = self._decrypt(
                "orders.street_address", order["street_address"]
            )
            address_changed = street_address != original_address
            zone_source = order["zone_source"]
            zone_detection_status = order["zone_detection_status"]
            if zone_changed:
                zone_source = "manual" if zone_id is not None else None
                zone_detection_status = (
                    "manual" if zone_id is not None else "unassigned"
                )
            elif address_changed:
                zone_source = "manual" if zone_id is not None else None
                zone_detection_status = (
                    "manual" if zone_id is not None else "unavailable"
                )

            connection.execute(
                """
                UPDATE orders
                SET recipient = ?, phone = ?, street_address = ?, floor = ?,
                    apartment = ?, intercom = ?, order_date = ?,
                    delivery_time = ?, delivery_time_end = ?, comment = ?,
                    courier_id = ?, zone_id = ?, zone_source = ?,
                    zone_detection_status = ?, latitude = ?, longitude = ?,
                    status = ?
                WHERE id = ?
                """,
                (
                    self._encrypt("orders.recipient", recipient),
                    self._encrypt("orders.phone", phone),
                    self._encrypt("orders.street_address", street_address),
                    self._encrypt("orders.floor", floor),
                    self._encrypt("orders.apartment", apartment),
                    self._encrypt("orders.intercom", intercom),
                    normalized_order_date,
                    delivery_time,
                    delivery_time_end,
                    self._encrypt("orders.comment", comment),
                    courier_id,
                    zone_id,
                    zone_source,
                    zone_detection_status,
                    None
                    if address_changed
                    else order["latitude"],
                    None
                    if address_changed
                    else order["longitude"],
                    status,
                    order_id,
                ),
            )
        return courier_changed

    def list_delivery_zones(self) -> list[dict[str, object]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, name, geometry
                FROM delivery_zones
                WHERE is_active = 1
                ORDER BY name, id
                """
            ).fetchall()
        return [
            {
                "id": row["id"],
                "name": row["name"],
                "geometry": json.loads(row["geometry"]),
            }
            for row in rows
        ]

    def list_delivery_zones_with_couriers(self) -> list[dict[str, object]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT z.id AS zone_id, z.name AS zone_name,
                       c.id AS courier_id, c.name AS courier_name
                FROM delivery_zones AS z
                LEFT JOIN courier_zone_assignments AS a ON a.zone_id = z.id
                LEFT JOIN couriers AS c
                    ON c.id = a.courier_id AND c.is_active = 1
                WHERE z.is_active = 1
                ORDER BY z.name, z.id, c.id
                """
            ).fetchall()

        zones: list[dict[str, object]] = []
        for row in rows:
            if not zones or zones[-1]["id"] != row["zone_id"]:
                zones.append(
                    {
                        "id": row["zone_id"],
                        "name": row["zone_name"],
                        "couriers": [],
                    }
                )
            if row["courier_id"] is not None:
                zones[-1]["couriers"].append(
                    {
                        "id": row["courier_id"],
                        "name": row["courier_name"],
                    }
                )
        for zone in zones:
            zone["couriers"].sort(
                key=lambda courier: (
                    str(courier["name"]).casefold(),
                    int(courier["id"]),
                )
            )
        return zones

    def replace_delivery_zones(
        self, zones: list[Mapping[str, object]]
    ) -> list[dict[str, object]]:
        prepared: list[tuple[int | None, str, str]] = []
        seen_ids: set[int] = set()
        seen_names: set[str] = set()
        for zone in zones:
            if not isinstance(zone, Mapping):
                raise ValueError("Некорректная зона.")
            name = zone.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Укажите название каждой зоны.")
            normalized_name = name.strip().casefold()
            if normalized_name in seen_names:
                raise ValueError("Названия зон должны быть уникальными.")
            seen_names.add(normalized_name)

            zone_id = zone.get("id")
            if zone_id is not None:
                if isinstance(zone_id, bool) or not isinstance(zone_id, int) or zone_id <= 0:
                    raise ValueError("Некорректный ID зоны.")
                if zone_id in seen_ids:
                    raise ValueError("ID зоны повторяется.")
                seen_ids.add(zone_id)

            geometry = validate_polygon(zone.get("geometry"))
            prepared.append(
                (
                    zone_id,
                    name.strip(),
                    json.dumps(geometry, ensure_ascii=False, separators=(",", ":")),
                )
            )

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            active_ids = {
                row["id"]
                for row in connection.execute(
                    "SELECT id FROM delivery_zones WHERE is_active = 1"
                )
            }
            if seen_ids - active_ids:
                raise ValueError("Одна из зон не найдена или уже удалена.")

            saved_ids = set()
            for zone_id, name, geometry_json in prepared:
                if zone_id is None:
                    cursor = connection.execute(
                        """
                        INSERT INTO delivery_zones (name, geometry, is_active)
                        VALUES (?, ?, 1)
                        """,
                        (name, geometry_json),
                    )
                    zone_id = cursor.lastrowid
                else:
                    connection.execute(
                        """
                        UPDATE delivery_zones
                        SET name = ?, geometry = ?, is_active = 1
                        WHERE id = ?
                        """,
                        (name, geometry_json, zone_id),
                    )
                saved_ids.add(zone_id)

            for zone_id in active_ids - saved_ids:
                connection.execute(
                    "UPDATE delivery_zones SET is_active = 0 WHERE id = ?",
                    (zone_id,),
                )
        return self.list_delivery_zones()

    def detect_delivery_zone(
        self, longitude: float, latitude: float
    ) -> tuple[int | None, str]:
        try:
            if isinstance(longitude, bool) or isinstance(latitude, bool):
                raise ValueError
            longitude = float(longitude)
            latitude = float(latitude)
        except (TypeError, ValueError) as error:
            raise ValueError("Некорректные координаты заказа.") from error
        if (
            not math.isfinite(longitude)
            or not math.isfinite(latitude)
            or not -180 <= longitude <= 180
            or not -90 <= latitude <= 90
        ):
            raise ValueError("Координаты заказа находятся вне допустимого диапазона.")

        zones = self.list_delivery_zones()
        matches: list[int] = []
        boundary = False
        for zone in zones:
            is_inside, is_boundary = point_in_polygon(
                longitude,
                latitude,
                zone["geometry"],
            )
            if is_inside:
                matches.append(int(zone["id"]))
            boundary = boundary or is_boundary
        if boundary or len(matches) > 1:
            return None, "ambiguous"
        if matches:
            return matches[0], "matched"
        return None, "outside"

    def add_courier(self, name: str, phone: str) -> int:
        name = name.strip()
        phone = phone.strip()
        if not name or not phone:
            raise ValueError("Заполните имя и номер телефона курьера.")

        try:
            with self._connection() as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO couriers (name, phone, phone_lookup)
                    VALUES (?, ?, ?)
                    """,
                    (
                        self._encrypt("couriers.name", name),
                        self._encrypt("couriers.phone", phone),
                        self._courier_lookup("phone", phone),
                    ),
                )
                return cursor.lastrowid
        except sqlite3.IntegrityError as error:
            raise ValueError("Курьер с таким номером уже существует.") from error

    def list_couriers(
        self, include_archived: bool = False
    ) -> list[dict[str, object]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT c.id, c.name, c.phone,
                       c.is_active, c.personal_data_purged_at,
                       GROUP_CONCAT(z.id) AS zone_ids
                FROM couriers AS c
                LEFT JOIN courier_zone_assignments AS a ON a.courier_id = c.id
                LEFT JOIN delivery_zones AS z
                    ON z.id = a.zone_id AND z.is_active = 1
                WHERE ? = 1 OR c.is_active = 1
                GROUP BY c.id
                ORDER BY c.name, c.id
                """,
                (int(include_archived),),
            ).fetchall()
        couriers = []
        for row in rows:
            courier = self._decode_courier_row(row)
            courier["zone_ids"] = (
                [int(zone_id) for zone_id in row["zone_ids"].split(",")]
                if row["zone_ids"]
                else []
            )
            couriers.append(courier)
        couriers.sort(
            key=lambda courier: (str(courier["name"]).casefold(), int(courier["id"]))
        )
        return couriers

    def archive_courier(self, courier_id: int) -> None:
        if (
            isinstance(courier_id, bool)
            or not isinstance(courier_id, int)
            or courier_id <= 0
        ):
            raise ValueError("Некорректный курьер.")
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE couriers
                SET is_active = 0, archived_at = ?
                WHERE id = ? AND is_active = 1
                """,
                (datetime.now(UTC).isoformat(), courier_id),
            )
            if cursor.rowcount == 0:
                raise LookupError("Активный курьер не найден.")

    def restore_courier(self, courier_id: int) -> None:
        if (
            isinstance(courier_id, bool)
            or not isinstance(courier_id, int)
            or courier_id <= 0
        ):
            raise ValueError("Некорректный курьер.")
        with self._connection() as connection:
            courier = connection.execute(
                """
                SELECT personal_data_purged_at
                FROM couriers WHERE id = ? AND is_active = 0
                """,
                (courier_id,),
            ).fetchone()
            if courier is None:
                raise LookupError("Архивный курьер не найден.")
            if courier["personal_data_purged_at"] is not None:
                raise LookupError(
                    "Данные курьера уже удалены по сроку хранения; "
                    "восстановить эту запись нельзя."
                )
            cursor = connection.execute(
                """
                UPDATE couriers
                SET is_active = 1, archived_at = NULL
                WHERE id = ? AND is_active = 0
                """,
                (courier_id,),
            )
            if cursor.rowcount == 0:
                raise LookupError("Архивный курьер не найден.")

    def delete_courier(self, courier_id: int) -> None:
        if (
            isinstance(courier_id, bool)
            or not isinstance(courier_id, int)
            or courier_id <= 0
        ):
            raise ValueError("Некорректный курьер.")

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            courier = connection.execute(
                "SELECT id FROM couriers WHERE id = ?", (courier_id,)
            ).fetchone()
            if courier is None:
                raise LookupError("Курьер не найден.")
            connection.execute(
                """
                UPDATE orders
                SET status = 'Новый'
                WHERE courier_id = ?
                  AND status IN ('Взят курьером', 'Доставляется', 'Назначен')
                """,
                (courier_id,),
            )
            connection.execute(
                "DELETE FROM couriers WHERE id = ?",
                (courier_id,),
            )

    def set_zone_couriers(self, zone_id: int, courier_ids: list[int]) -> None:
        if (
            isinstance(zone_id, bool)
            or not isinstance(zone_id, int)
            or zone_id <= 0
            or not isinstance(courier_ids, list)
            or any(
                isinstance(courier_id, bool)
                or not isinstance(courier_id, int)
                or courier_id <= 0
                for courier_id in courier_ids
            )
        ):
            raise ValueError("Некорректный список курьеров или зона.")
        normalized_ids = sorted(set(courier_ids))

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                """
                SELECT 1 FROM delivery_zones
                WHERE id = ? AND is_active = 1
                """,
                (zone_id,),
            ).fetchone() is None:
                raise ValueError("Зона не найдена или уже не активна.")

            for courier_id in normalized_ids:
                if connection.execute(
                    "SELECT 1 FROM couriers WHERE id = ? AND is_active = 1",
                    (courier_id,),
                ).fetchone() is None:
                    raise ValueError("Выбранный курьер не найден или находится в архиве.")

            connection.execute(
                """
                DELETE FROM courier_zone_assignments
                WHERE zone_id = ? AND courier_id IN (
                    SELECT id FROM couriers WHERE is_active = 1
                )
                """,
                (zone_id,),
            )
            connection.executemany(
                """
                INSERT INTO courier_zone_assignments (courier_id, zone_id)
                VALUES (?, ?)
                """,
                [(courier_id, zone_id) for courier_id in normalized_ids],
            )








    def assign_courier(self, order_id: int, courier_phone: str | None) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            order = connection.execute(
                "SELECT courier_id, status FROM orders WHERE id = ?",
                (order_id,),
            ).fetchone()
            if order is None:
                raise LookupError("Заказ не найден.")

            courier_id = None
            if courier_phone is not None:
                courier = connection.execute(
                    "SELECT id, is_active FROM couriers WHERE phone_lookup = ?",
                    (self._courier_lookup("phone", courier_phone.strip()),),
                ).fetchone()
                if courier is None:
                    raise ValueError("Курьер с таким номером не найден.")
                if not courier["is_active"]:
                    raise ValueError("Нельзя назначить курьера из архива.")
                courier_id = courier["id"]

            if order["courier_id"] == courier_id:
                return
            if order["status"] == "Доставлен":
                raise ValueError("Нельзя изменить курьера у доставленного заказа.")

            connection.execute(
                """
                UPDATE orders
                SET courier_id = ?, status = ?
                WHERE id = ?
                """,
                (
                    courier_id,
                    "Взят курьером" if courier_id is not None else "Новый",
                    order_id,
                ),
            )

    def update_order_assignment(
        self,
        order_id: int,
        courier_phone: str | None,
        zone_id: int | None,
    ) -> bool:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            order = connection.execute(
                """
                SELECT courier_id, zone_id, status, zone_source,
                       zone_detection_status
                FROM orders WHERE id = ?
                """,
                (order_id,),
            ).fetchone()
            if order is None:
                raise LookupError("Заказ не найден.")

            courier_id = None
            if courier_phone is not None:
                courier = connection.execute(
                    "SELECT id, is_active FROM couriers WHERE phone_lookup = ?",
                    (self._courier_lookup("phone", courier_phone.strip()),),
                ).fetchone()
                if courier is None:
                    raise ValueError("Курьер с таким номером не найден.")
                if (
                    not courier["is_active"]
                    and order["courier_id"] != courier["id"]
                ):
                    raise ValueError("Нельзя назначить курьера из архива.")
                courier_id = courier["id"]

            courier_changed = order["courier_id"] != courier_id
            zone_changed = order["zone_id"] != zone_id
            if zone_changed and zone_id is not None and connection.execute(
                "SELECT 1 FROM delivery_zones WHERE id = ? AND is_active = 1",
                (zone_id,),
            ).fetchone() is None:
                raise ValueError("Зона не найдена или уже не активна.")
            if order["status"] == "Доставлен" and courier_changed:
                raise ValueError("Нельзя изменить курьера у доставленного заказа.")
            if not courier_changed and not zone_changed:
                return False

            status = order["status"]
            if courier_changed:
                status = "Взят курьером" if courier_id is not None else "Новый"
            connection.execute(
                """
                UPDATE orders
                SET courier_id = ?, zone_id = ?, zone_source = ?,
                    zone_detection_status = ?, status = ?
                WHERE id = ?
                """,
                (
                    courier_id,
                    zone_id,
                    ("manual" if zone_id is not None else None)
                    if zone_changed
                    else order["zone_source"],
                    ("manual" if zone_id is not None else "unassigned")
                    if zone_changed
                    else order["zone_detection_status"],
                    status,
                    order_id,
                ),
            )
        return courier_changed

    def assign_unassigned_order(self, order_id: int, courier_id: int) -> bool:
        if (
            isinstance(order_id, bool)
            or not isinstance(order_id, int)
            or order_id <= 0
            or isinstance(courier_id, bool)
            or not isinstance(courier_id, int)
            or courier_id <= 0
        ):
            raise ValueError("Некорректный заказ или курьер.")

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            order = connection.execute(
                "SELECT courier_id, status FROM orders WHERE id = ?",
                (order_id,),
            ).fetchone()
            if order is None:
                raise LookupError("Заказ не найден.")
            if order["courier_id"] is not None:
                return False
            if order["status"] in {
                "delivered",
                "Delivered",
                "DELIVERED",
                "доставлен",
                "Доставлен",
                "ДОСТАВЛЕН",
                "доставлено",
                "Доставлено",
                "ДОСТАВЛЕНО",
                "cancelled",
                "Cancelled",
                "CANCELLED",
                "canceled",
                "Canceled",
                "CANCELED",
                "отменен",
                "Отменен",
                "ОТМЕНЕН",
                "отменён",
                "Отменён",
                "ОТМЕНЁН",
            }:
                return False

            courier = connection.execute(
                "SELECT is_active FROM couriers WHERE id = ?",
                (courier_id,),
            ).fetchone()
            if courier is None:
                raise ValueError("Курьер не найден.")
            if not courier["is_active"]:
                raise ValueError("Нельзя назначить курьера из архива.")

            connection.execute(
                """
                UPDATE orders
                SET courier_id = ?, status = 'Взят курьером'
                WHERE id = ? AND courier_id IS NULL
                """,
                (courier_id, order_id),
            )
        return True

    def set_order_zone(self, order_id: int, zone_id: int | None) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if zone_id is not None and connection.execute(
                "SELECT 1 FROM delivery_zones WHERE id = ? AND is_active = 1",
                (zone_id,),
            ).fetchone() is None:
                raise ValueError("Зона не найдена или уже не активна.")
            cursor = connection.execute(
                """
                UPDATE orders
                SET zone_id = ?, zone_source = ?, zone_detection_status = ?
                WHERE id = ?
                """,
                (
                    zone_id,
                    "manual" if zone_id is not None else None,
                    "manual" if zone_id is not None else "unassigned",
                    order_id,
                ),
            )
            if cursor.rowcount == 0:
                raise LookupError("Заказ не найден.")


    def set_order_status_for_courier(
        self,
        order_id: int,
        courier_id: int,
        status: str,
    ) -> dict[str, object]:
        if (
            isinstance(order_id, bool)
            or not isinstance(order_id, int)
            or order_id <= 0
            or isinstance(courier_id, bool)
            or not isinstance(courier_id, int)
            or courier_id <= 0
        ):
            raise ValueError("Некорректный заказ или курьер.")
        if status not in {"Доставляется", "Доставлен"}:
            raise ValueError("Курьеру недоступен выбранный статус.")

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT o.*, c.id AS assigned_courier_id,
                       c.name AS courier_name, c.phone AS courier_phone,
                       z.name AS zone_name
                FROM orders AS o
                JOIN couriers AS c
                    ON c.id = o.courier_id AND c.is_active = 1
                LEFT JOIN delivery_zones AS z ON z.id = o.zone_id
                WHERE o.id = ? AND o.courier_id = ?
                """,
                (order_id, courier_id),
            ).fetchone()
            if row is None:
                raise LookupError("Заказ не найден.")

            current_status = row["status"]
            if current_status == status or (
                current_status == "Доставлен" and status == "Доставляется"
            ):
                return {"changed": False, "order": self._decode_order_row(row)}

            allowed_next_status = {
                "Взят курьером": "Доставляется",
                "Доставляется": "Доставлен",
            }.get(current_status)
            if allowed_next_status != status:
                raise ValueError("Заказ больше не доступен для изменения.")

            delivered_at = row["delivered_at"]
            completed_at = row["completed_at"]
            if status == "Доставлен":
                delivered_at = completed_at = datetime.now(UTC).isoformat()
            connection.execute(
                """
                UPDATE orders
                SET status = ?, delivered_at = ?, completed_at = ?
                WHERE id = ? AND courier_id = ?
                """,
                (status, delivered_at, completed_at, order_id, courier_id),
            )
            updated = connection.execute(
                """
                SELECT o.*, c.name AS courier_name, c.phone AS courier_phone,
                       z.name AS zone_name
                FROM orders AS o
                LEFT JOIN couriers AS c ON c.id = o.courier_id
                LEFT JOIN delivery_zones AS z ON z.id = o.zone_id
                WHERE o.id = ?
                """,
                (order_id,),
            ).fetchone()
        return {"changed": True, "order": self._decode_order_row(updated)}

    def list_courier_delivery_history(
        self,
        courier_id: int,
        delivery_date: date | str,
    ) -> list[dict[str, object]]:
        requested_date = (
            delivery_date.isoformat()
            if isinstance(delivery_date, date)
            else delivery_date
        )
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, order_no, recipient, phone, street_address,
                       order_date, delivery_time, comment, delivered_at,
                       delivery_fee_kopecks, is_paid, paid_at
                FROM orders
                WHERE courier_id = ?
                  AND status = 'Доставлен'
                  AND order_date = ?
                ORDER BY delivered_at, delivery_time, id
                """,
                (courier_id, requested_date),
            ).fetchall()
        return [self._decode_order_row(row) for row in rows]

    def list_courier_unpaid_history(
        self,
        courier_id: int,
        before_date: date | str,
    ) -> list[dict[str, int | str]]:
        requested_date = (
            before_date.isoformat()
            if isinstance(before_date, date)
            else before_date
        )
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT order_date,
                       COUNT(*) AS unpaid_orders,
                       SUM(CASE WHEN delivery_fee_kopecks IS NULL THEN 1 ELSE 0 END)
                           AS missing_amounts,
                       SUM(COALESCE(delivery_fee_kopecks, 0)) AS unpaid_total
                FROM orders
                WHERE courier_id = ?
                  AND status = 'Доставлен'
                  AND is_paid = 0
                  AND order_date < ?
                GROUP BY order_date
                ORDER BY order_date DESC
                """,
                (courier_id, requested_date),
            ).fetchall()
        return [
            {
                "order_date": str(row["order_date"]),
                "unpaid_orders": int(row["unpaid_orders"]),
                "missing_amounts": int(row["missing_amounts"]),
                "unpaid_total": int(row["unpaid_total"]),
            }
            for row in rows
        ]

    def save_courier_delivery_amounts(
        self,
        courier_id: int,
        delivery_date: date | str,
        amounts: Mapping[int, int | None],
    ) -> None:
        requested_date = (
            delivery_date.isoformat()
            if isinstance(delivery_date, date)
            else delivery_date
        )
        for amount in amounts.values():
            if amount is not None and (
                isinstance(amount, bool)
                or not isinstance(amount, int)
                or not 0 <= amount <= 999_999_999
            ):
                raise ValueError("Сумма оплаты должна быть от 0 до 9 999 999,99 ₽.")

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT id, is_paid
                FROM orders
                WHERE courier_id = ?
                  AND status = 'Доставлен'
                  AND order_date = ?
                """,
                (courier_id, requested_date),
            ).fetchall()
            eligible = {row["id"]: row["is_paid"] for row in rows}
            if set(amounts) - eligible.keys():
                raise ValueError("Один из заказов уже не относится к этой истории.")
            if any(
                amount is None and eligible[order_id]
                for order_id, amount in amounts.items()
            ):
                raise ValueError("Нельзя удалить сумму уже оплаченного заказа.")

            connection.executemany(
                """
                UPDATE orders
                SET delivery_fee_kopecks = ?
                WHERE id = ? AND courier_id = ? AND status = 'Доставлен'
                  AND order_date = ?
                """,
                (
                    (amount, order_id, courier_id, requested_date)
                    for order_id, amount in amounts.items()
                ),
            )

    def set_courier_delivery_paid(
        self,
        order_id: int,
        courier_id: int,
        is_paid: bool,
    ) -> None:
        if not isinstance(is_paid, bool):
            raise ValueError("Некорректный статус оплаты.")

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            order = connection.execute(
                """
                SELECT delivery_fee_kopecks, is_paid
                FROM orders
                WHERE id = ? AND courier_id = ? AND status = 'Доставлен'
                """,
                (order_id, courier_id),
            ).fetchone()
            if order is None:
                raise LookupError("Доставленный заказ этого курьера не найден.")
            if is_paid and order["delivery_fee_kopecks"] is None:
                raise ValueError("Сначала укажите и сохраните сумму за заказ.")
            if bool(order["is_paid"]) == is_paid:
                return

            paid_at = datetime.now().astimezone().isoformat() if is_paid else None
            connection.execute(
                "UPDATE orders SET is_paid = ?, paid_at = ? WHERE id = ?",
                (int(is_paid), paid_at, order_id),
            )
