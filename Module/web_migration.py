import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from Module.order_storage import OrderStore


ORDER_PERSONAL_FIELDS = (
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
COURIER_PERSONAL_FIELDS = ("name", "phone")
ORDER_COLUMNS = (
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
    "zone_id",
    "zone_source",
    "zone_detection_status",
    "latitude",
    "longitude",
    "delivered_at",
    "completed_at",
    "delivery_fee_kopecks",
    "is_paid",
    "paid_at",
    "personal_data_purged_at",
)


def import_legacy_database(
    source_path: str | Path,
    destination_path: str | Path,
    *,
    source_passphrase: str,
    destination_passphrase: str,
) -> dict[str, int]:
    source_path = Path(source_path).expanduser().resolve()
    destination_path = Path(destination_path).expanduser().resolve()
    if source_path == destination_path:
        raise ValueError("Исходная и новая базы должны иметь разные пути.")
    if not source_path.is_file():
        raise FileNotFoundError(f"Исходная база не найдена: {source_path}")

    destination = OrderStore(
        destination_path,
        passphrase=destination_passphrase,
    )

    with tempfile.TemporaryDirectory(prefix="trava-legacy-import-") as temp_dir:
        snapshot_path = Path(temp_dir) / "legacy-snapshot.sqlite3"
        with (
            closing(
                sqlite3.connect(
                    f"{source_path.as_uri()}?mode=ro",
                    uri=True,
                )
            ) as source_connection,
            closing(sqlite3.connect(snapshot_path)) as snapshot_connection,
        ):
            source_connection.backup(snapshot_connection)
        source = OrderStore(snapshot_path, passphrase=source_passphrase)
        with source._connection() as connection:
            couriers = [
                source._decode_courier_row(row)
                for row in connection.execute(
                    "SELECT * FROM couriers ORDER BY id"
                ).fetchall()
            ]
            zones = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT id, name, geometry, is_active
                    FROM delivery_zones ORDER BY id
                    """
                ).fetchall()
            ]
            assignments = [
                tuple(row)
                for row in connection.execute(
                    """
                    SELECT courier_id, zone_id FROM courier_zone_assignments
                    ORDER BY courier_id, zone_id
                    """
                ).fetchall()
            ]
            orders = [
                source._decode_order_row(row)
                for row in connection.execute(
                    "SELECT * FROM orders ORDER BY id"
                ).fetchall()
            ]

    with destination._connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        for table in ("orders", "couriers", "delivery_zones"):
            exists = connection.execute(
                f"SELECT 1 FROM {table} LIMIT 1"
            ).fetchone()
            if exists:
                raise ValueError(
                    "Новая база не пуста. Импортируйте данные до создания "
                    "профилей и новых заказов."
                )
        has_web_users = connection.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'web_users'
            """
        ).fetchone()
        if has_web_users and connection.execute(
            "SELECT 1 FROM web_users LIMIT 1"
        ).fetchone():
            raise ValueError(
                "Новая база уже содержит пользователей. Импортируйте данные "
                "до создания профилей и новых заказов."
            )

        for courier in couriers:
            is_purged = courier["personal_data_purged_at"] is not None
            values = {
                field: destination._encrypt(
                    f"couriers.{field}", courier[field]
                )
                for field in COURIER_PERSONAL_FIELDS
            }
            connection.execute(
                """
                INSERT INTO couriers (
                    id, name, phone, telegram_chat_id, telegram_user_id,
                    telegram_username, link_code_hash, link_code_created_at,
                    is_active, phone_lookup, telegram_chat_id_lookup,
                    telegram_user_id_lookup, archived_at, personal_data_purged_at
                ) VALUES (?, ?, ?, NULL, NULL, NULL, NULL, NULL, ?, ?, NULL, NULL, ?, ?)
                """,
                (
                    courier["id"],
                    values["name"],
                    values["phone"],
                    courier["is_active"],
                    None
                    if is_purged
                    else destination.data_cipher.lookup(
                        "courier.phone", courier["phone"]
                    ),
                    courier["archived_at"],
                    courier["personal_data_purged_at"],
                ),
            )

        connection.executemany(
            """
            INSERT INTO delivery_zones (id, name, geometry, is_active)
            VALUES (?, ?, ?, ?)
            """,
            [
                (zone["id"], zone["name"], zone["geometry"], zone["is_active"])
                for zone in zones
            ],
        )
        connection.executemany(
            """
            INSERT INTO courier_zone_assignments (courier_id, zone_id)
            VALUES (?, ?)
            """,
            assignments,
        )

        placeholders = ", ".join("?" for _ in ORDER_COLUMNS)
        column_names = ", ".join(ORDER_COLUMNS)
        insert_order = (
            f"INSERT INTO orders ({column_names}) VALUES ({placeholders})"
        )
        for order in orders:
            personal_values = {
                field: destination._encrypt(f"orders.{field}", order[field])
                for field in ORDER_PERSONAL_FIELDS
            }
            values = dict(order)
            values.update(personal_values)
            connection.execute(
                insert_order,
                tuple(values[field] for field in ORDER_COLUMNS),
            )

    return {
        "couriers": len(couriers),
        "zones": len(zones),
        "orders": len(orders),
    }
