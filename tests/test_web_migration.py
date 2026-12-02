import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path

from Module.order_storage import OrderStore
from Module.web_migration import import_legacy_database


class WebMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.source_path = Path(self.temp_dir.name) / "orders.sqlite3"
        self.destination_path = Path(self.temp_dir.name) / "trava_web.sqlite3"
        self.source = OrderStore(self.source_path, passphrase="source-passphrase")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_import_copies_business_data_and_reencrypts_personal_fields(self):
        courier_id = self.source.add_courier("Курьер", "+7 911 111-11-11")
        zone = self.source.replace_delivery_zones(
            [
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
        )[0]
        self.source.set_zone_couriers(zone["id"], [courier_id])
        order_id = self.source.create_order(
            recipient="Получатель",
            phone="+7 900 000-00-00",
            street_address="Ленина, 10",
            order_date=date.today(),
            zone_id=zone["id"],
        )
        self.source.assign_courier(order_id, "+7 911 111-11-11")
        self.source.set_order_status_for_courier(
            order_id, courier_id, "Доставляется"
        )
        self.source.set_order_status_for_courier(
            order_id, courier_id, "Доставлен"
        )
        self.source.save_courier_delivery_amounts(
            courier_id, date.today(), {order_id: 25_000}
        )
        self.source.set_courier_delivery_paid(order_id, courier_id, True)
        source_hash = hashlib.sha256(self.source_path.read_bytes()).digest()

        result = import_legacy_database(
            self.source_path,
            self.destination_path,
            source_passphrase="source-passphrase",
            destination_passphrase="destination-passphrase",
        )
        self.assertEqual(result, {"couriers": 1, "zones": 1, "orders": 1})

        destination = OrderStore(
            self.destination_path,
            passphrase="destination-passphrase",
        )
        imported_order = destination.get_order(order_id)
        self.assertEqual(imported_order["recipient"], "Получатель")
        self.assertEqual(imported_order["courier_id"], courier_id)
        self.assertEqual(imported_order["zone_id"], zone["id"])
        self.assertEqual(imported_order["delivery_fee_kopecks"], 25_000)
        self.assertTrue(imported_order["is_paid"])
        self.assertEqual(
            destination.list_delivery_zones_with_couriers()[0]["couriers"][0][
                "id"
            ],
            courier_id,
        )
        imported_courier = destination.list_couriers()[0]
        self.assertEqual(imported_courier["name"], "Курьер")
        self.assertIsNone(imported_courier["telegram_chat_id"])

        with closing(sqlite3.connect(self.source_path)) as source_connection:
            source_recipient = source_connection.execute(
                "SELECT recipient FROM orders WHERE id = ?", (order_id,)
            ).fetchone()[0]
        with closing(sqlite3.connect(self.destination_path)) as target_connection:
            target_recipient = target_connection.execute(
                "SELECT recipient FROM orders WHERE id = ?", (order_id,)
            ).fetchone()[0]
        self.assertNotEqual(source_recipient, target_recipient)
        self.assertEqual(
            hashlib.sha256(self.source_path.read_bytes()).digest(),
            source_hash,
        )

    def test_import_refuses_same_or_nonempty_destination(self):
        with self.assertRaisesRegex(ValueError, "разные пути"):
            import_legacy_database(
                self.source_path,
                self.source_path,
                source_passphrase="source-passphrase",
                destination_passphrase="destination-passphrase",
            )

        destination = OrderStore(
            self.destination_path,
            passphrase="destination-passphrase",
        )
        destination.add_courier("Уже есть", "+7 922 222-22-22")
        with self.assertRaisesRegex(ValueError, "не пуста"):
            import_legacy_database(
                self.source_path,
                self.destination_path,
                source_passphrase="source-passphrase",
                destination_passphrase="destination-passphrase",
            )


if __name__ == "__main__":
    unittest.main()
