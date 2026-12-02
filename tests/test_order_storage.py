import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from Module.order_storage import OrderStore
from Module.data_protection import InvalidPassphraseError

TEST_PASSPHRASE = "test-passphrase"


class OrderStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "orders.sqlite3"
        self.store = OrderStore(self.database_path, passphrase=TEST_PASSPHRASE)

    def tearDown(self):
        self.temp_dir.cleanup()

    def create_order(self, **overrides):
        values = {
            "recipient": "Иван",
            "phone": "+7 900 000-00-00",
            "street_address": "Ленина, 10",
            "floor": "3",
            "apartment": "12",
            "intercom": "12К",
            "order_date": date(2026, 11, 27),
            "delivery_time": "12:30",
            "comment": "Позвонить заранее",
        }
        values.update(overrides)
        return self.store.create_order(**values)

    def test_orders_are_saved_and_assigned_sequential_numbers(self):
        first_id = self.create_order()
        second_id = self.create_order(
            order_date=date(2026, 11, 28),
            recipient="Мария",
        )

        self.assertEqual(first_id, 1)
        self.assertEqual(second_id, 2)
        self.assertEqual(
            self.store.list_orders(date(2026, 11, 27))[0]["order_no"],
            "ORD-000001",
        )
        self.assertEqual(
            self.store.list_orders(date(2026, 11, 28))[0]["order_no"],
            "ORD-000002",
        )

    def test_personal_fields_are_encrypted_and_wrong_passphrase_is_rejected(self):
        order_id = self.create_order()
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 12345, 12345, "courier")
        with closing(sqlite3.connect(self.database_path)) as connection:
            order_row = connection.execute(
                "SELECT recipient, phone, street_address FROM orders WHERE id = ?",
                (order_id,),
            ).fetchone()
            courier_row = connection.execute(
                """
                SELECT name, phone, telegram_chat_id, telegram_user_id,
                       telegram_username, phone_lookup,
                       telegram_chat_id_lookup, telegram_user_id_lookup
                FROM couriers WHERE id = ?
                """,
                (courier_id,),
            ).fetchone()

        self.assertTrue(all(value.startswith("enc:v1:") for value in order_row))
        self.assertTrue(
            all(value.startswith("enc:v1:") for value in courier_row[:5])
        )
        self.assertTrue(
            all(value.startswith("hmac:v1:") for value in courier_row[5:])
        )
        self.assertEqual(self.store.get_order(order_id)["recipient"], "Иван")
        with self.assertRaises(InvalidPassphraseError):
            OrderStore(self.database_path, passphrase="another-test-passphrase")

    def test_retention_purges_old_orders_and_archived_courier_data_once(self):
        old_date = date.today() - timedelta(days=120)
        order_id = self.create_order(order_date=old_date)
        recent_order_id = self.create_order(order_date=old_date)
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        link_code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(link_code, 12345, 12345, "courier")
        self.store.archive_courier(courier_id)
        old_timestamp = datetime.combine(
            old_date, datetime.min.time(), tzinfo=UTC
        ).isoformat()
        with self.store._connection() as connection:
            connection.execute(
                """
                UPDATE orders
                SET status = 'Доставлен', delivered_at = ?, completed_at = ?
                WHERE id = ?
                """,
                (old_timestamp, old_timestamp, order_id),
            )
            recent_completion = (
                datetime.now(UTC) - timedelta(days=89)
            ).isoformat()
            connection.execute(
                """
                UPDATE orders
                SET status = 'Доставлен', completed_at = ?
                WHERE id = ?
                """,
                (recent_completion, recent_order_id),
            )
            connection.execute(
                "UPDATE couriers SET archived_at = ? WHERE id = ?",
                (old_timestamp, courier_id),
            )

        result = self.store.purge_expired_personal_data()

        self.assertEqual(result, {"orders": 1, "couriers": 1})
        order = self.store.get_order(order_id)
        self.assertEqual(order["recipient"], "")
        self.assertEqual(order["phone"], "")
        self.assertIsNone(order["latitude"])
        self.assertEqual(
            self.store.get_order(recent_order_id)["recipient"],
            "Иван",
        )
        courier = self.store.list_couriers(include_archived=True)[0]
        self.assertEqual(courier["name"], "Данные удалены")
        self.assertEqual(courier["phone"], "")
        self.assertIsNone(courier["telegram_chat_id"])
        self.assertFalse(self.store.has_privacy_consent(12345, "v1"))
        with self.assertRaisesRegex(ValueError, "удалены по сроку хранения"):
            self.store.update_order(
                order_id,
                recipient="Иван",
                phone="+7 900 000-00-00",
                street_address="Ленина, 10",
                floor="",
                apartment="",
                intercom="",
                order_date=old_date,
                delivery_time="",
                delivery_time_end="",
                comment="",
                courier_phone=None,
                zone_id=None,
            )
        self.assertEqual(
            self.store.purge_expired_personal_data(),
            {"orders": 0, "couriers": 0},
        )

    def test_order_counts_include_delivered_orders_for_selected_date(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 12345, 67890, "courier")
        self.create_order()
        delivered_order_id = self.create_order(recipient="Доставлен")
        self.create_order(order_date=date(2026, 11, 28))
        self.store.assign_courier(delivered_order_id, "+7 911 111-11-11")
        self.store.set_courier_order_status(
            delivered_order_id,
            12345,
            67890,
            "Доставляется",
        )
        self.store.set_courier_order_status(
            delivered_order_id,
            12345,
            67890,
            "Доставлен",
        )

        self.assertEqual(
            self.store.get_order_counts(date(2026, 11, 27)),
            {"total": 2, "delivered": 1},
        )
        self.assertEqual(
            self.store.get_order_counts(date(2026, 11, 28)),
            {"total": 1, "delivered": 0},
        )

    def test_web_courier_can_only_see_and_advance_own_assigned_orders(self):
        first_courier_id = self.store.add_courier(
            "Первый курьер", "+7 911 111-11-11"
        )
        second_courier_id = self.store.add_courier(
            "Второй курьер", "+7 922 222-22-22"
        )
        first_order_id = self.create_order(order_date=date.today())
        second_order_id = self.create_order(order_date=date.today())
        self.store.assign_courier(first_order_id, "+7 911 111-11-11")
        self.store.assign_courier(second_order_id, "+7 922 222-22-22")

        first_orders = self.store.list_orders_for_courier(
            first_courier_id, date.today()
        )
        self.assertEqual([order["id"] for order in first_orders], [first_order_id])
        with self.assertRaisesRegex(LookupError, "не найден"):
            self.store.set_order_status_for_courier(
                second_order_id, first_courier_id, "Доставляется"
            )

        started = self.store.set_order_status_for_courier(
            first_order_id, first_courier_id, "Доставляется"
        )
        self.assertEqual(started["order"]["status"], "Доставляется")
        delivered = self.store.set_order_status_for_courier(
            first_order_id, first_courier_id, "Доставлен"
        )
        self.assertEqual(delivered["order"]["status"], "Доставлен")
        self.assertIsNotNone(delivered["order"]["delivered_at"])
        self.assertEqual(
            self.store.list_orders_for_courier(first_courier_id, date.today()), []
        )

    def test_delete_order_removes_existing_order_and_rejects_missing_id(self):
        order_id = self.create_order()

        self.store.delete_order(order_id)

        self.assertIsNone(self.store.get_order(order_id))
        self.assertEqual(self.store.list_orders(date(2026, 11, 27)), [])
        with self.assertRaisesRegex(LookupError, "не найден"):
            self.store.delete_order(order_id)

    def test_delivery_time_range_is_saved_and_validated(self):
        order_id = self.create_order(
            delivery_time="10:00",
            delivery_time_end="12:30",
        )
        order = self.store.get_order(order_id)
        self.assertEqual(order["delivery_time"], "10:00")
        self.assertEqual(order["delivery_time_end"], "12:30")

        with self.assertRaisesRegex(ValueError, "начало"):
            self.create_order(delivery_time="", delivery_time_end="12:30")
        with self.assertRaisesRegex(ValueError, "раньше"):
            self.create_order(delivery_time="14:00", delivery_time_end="12:00")

    def test_update_order_saves_fields_and_validates_before_writing(self):
        zone = self.store.replace_delivery_zones(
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
        courier_phone = "+7 911 111-11-11"
        self.store.add_courier("Курьер", courier_phone)
        order_id = self.create_order(
            zone_source="auto",
            zone_detection_status="matched",
            latitude=58.5,
            longitude=49.5,
        )
        updated_fields = {
            "recipient": "Мария",
            "phone": "+7 900 111-22-33",
            "street_address": "Мира, 20",
            "floor": "5",
            "apartment": "42",
            "intercom": "42",
            "order_date": date(2026, 12, 1),
            "delivery_time": "10:00",
            "delivery_time_end": "12:30",
            "comment": "Позвонить у подъезда",
            "courier_phone": courier_phone,
            "zone_id": zone["id"],
        }

        courier_changed = self.store.update_order(order_id, **updated_fields)

        self.assertTrue(courier_changed)
        saved = self.store.get_order(order_id)
        self.assertEqual(saved["recipient"], "Мария")
        self.assertEqual(saved["phone"], "+7 900 111-22-33")
        self.assertEqual(saved["street_address"], "Мира, 20")
        self.assertEqual(saved["floor"], "5")
        self.assertEqual(saved["apartment"], "42")
        self.assertEqual(saved["intercom"], "42")
        self.assertEqual(saved["order_date"], "2026-12-01")
        self.assertEqual(saved["delivery_time"], "10:00")
        self.assertEqual(saved["delivery_time_end"], "12:30")
        self.assertEqual(saved["comment"], "Позвонить у подъезда")
        self.assertEqual(saved["courier_phone"], courier_phone)
        self.assertEqual(saved["zone_id"], zone["id"])
        self.assertEqual(saved["zone_source"], "manual")
        self.assertEqual(saved["zone_detection_status"], "manual")
        self.assertIsNone(saved["latitude"])
        self.assertIsNone(saved["longitude"])
        self.assertFalse(self.store.update_order(order_id, **updated_fields))

        with self.assertRaisesRegex(ValueError, "раньше"):
            self.store.update_order(
                order_id,
                **{
                    **updated_fields,
                    "delivery_time": "14:00",
                    "delivery_time_end": "12:00",
                },
            )
        unchanged = self.store.get_order(order_id)
        self.assertEqual(unchanged["delivery_time"], "10:00")
        self.assertEqual(unchanged["recipient"], "Мария")

    def test_order_fields_persist_and_courier_assignment_updates_phone(self):
        order_id = self.create_order()
        self.store.add_courier("Курьер", "+7 911 111-11-11")
        self.assertTrue(
            self.store.update_order_assignment(
                order_id,
                "+7 911 111-11-11",
                None,
            )
        )
        saved = self.store.list_orders(date(2026, 11, 27))[0]
        self.assertEqual(saved["floor"], "3")
        self.assertEqual(saved["apartment"], "12")
        self.assertEqual(saved["intercom"], "12К")
        self.assertEqual(saved["comment"], "Позвонить заранее")
        self.assertEqual(saved["courier_phone"], "+7 911 111-11-11")
        self.assertEqual(saved["status"], "Взят курьером")

        self.assertTrue(
            self.store.update_order_assignment(order_id, None, None)
        )
        unassigned = self.store.list_orders(date(2026, 11, 27))[0]
        self.assertIsNone(unassigned["courier_phone"])
        self.assertEqual(unassigned["status"], "Новый")

    def test_archiving_courier_preserves_history_and_zone_links(self):
        zone = self.store.replace_delivery_zones(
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
                                [49.0, 58.0],
                            ]
                        ],
                    },
                }
            ]
        )[0]
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        self.store.set_zone_couriers(zone["id"], [courier_id])
        order_id = self.create_order()
        self.store.update_order_assignment(
            order_id,
            "+7 911 111-11-11",
            zone["id"],
        )
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 12345, 67890, "courier")

        self.store.archive_courier(courier_id)

        self.assertEqual(self.store.list_couriers(), [])
        archived = self.store.list_couriers(include_archived=True)[0]
        self.assertEqual(archived["is_active"], 0)
        self.assertEqual(archived["zone_ids"], [zone["id"]])
        self.assertEqual(
            self.store.get_order(order_id)["courier_name"],
            "Курьер",
        )
        self.assertEqual(
            self.store.get_courier_by_telegram_chat_id(12345)["id"],
            courier_id,
        )
        self.assertEqual(
            self.store.list_delivery_zones_with_couriers()[0]["couriers"],
            [],
        )
        with self.assertRaisesRegex(LookupError, "Активный курьер"):
            self.store.create_telegram_link_code(courier_id)
        with self.assertRaisesRegex(ValueError, "архив"):
            self.store.set_zone_couriers(zone["id"], [courier_id])

        self.store.restore_courier(courier_id)

        restored = self.store.list_couriers()[0]
        self.assertEqual(restored["is_active"], 1)
        self.assertEqual(
            self.store.list_delivery_zones_with_couriers()[0]["couriers"][0]["id"],
            courier_id,
        )

    def test_archived_courier_cannot_be_assigned_to_new_orders(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        self.store.archive_courier(courier_id)
        order_id = self.create_order()

        with self.assertRaisesRegex(ValueError, "архива"):
            self.store.update_order_assignment(
                order_id,
                "+7 911 111-11-11",
                None,
            )

    def test_permanent_courier_deletion_unassigns_active_orders_and_keeps_history(self):
        zone = self.store.replace_delivery_zones(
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
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        self.store.set_zone_couriers(zone["id"], [courier_id])
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 12345, 67890, "courier")

        active_order_id = self.create_order()
        delivered_order_id = self.create_order(
            recipient="Мария",
            order_date=date.today(),
        )
        for order_id in (active_order_id, delivered_order_id):
            self.store.update_order_assignment(
                order_id,
                "+7 911 111-11-11",
                zone["id"],
            )
        self.store.set_courier_order_status(
            delivered_order_id,
            12345,
            67890,
            "Доставляется",
        )
        self.store.set_courier_order_status(
            delivered_order_id,
            12345,
            67890,
            "Доставлен",
        )
        self.store.save_courier_delivery_amounts(
            courier_id,
            date.today(),
            {delivered_order_id: 12500},
        )
        self.store.set_courier_delivery_paid(
            delivered_order_id,
            courier_id,
            True,
        )

        self.store.delete_courier(courier_id)

        self.assertEqual(self.store.list_couriers(include_archived=True), [])
        self.assertIsNone(self.store.get_courier_by_telegram_chat_id(12345))
        self.assertEqual(
            self.store.list_delivery_zones_with_couriers()[0]["couriers"],
            [],
        )
        active_order = self.store.get_order(active_order_id)
        self.assertIsNone(active_order["courier_id"])
        self.assertEqual(active_order["status"], "Новый")
        delivered_order = self.store.get_order(delivered_order_id)
        self.assertIsNone(delivered_order["courier_id"])
        self.assertEqual(delivered_order["status"], "Доставлен")
        self.assertEqual(delivered_order["delivery_fee_kopecks"], 12500)
        self.assertEqual(delivered_order["is_paid"], 1)

    def test_delivery_zone_matching_and_manual_order_assignment(self):
        zone = self.store.replace_delivery_zones(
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
        self.assertEqual(
            self.store.detect_delivery_zone(49.5, 58.5),
            (zone["id"], "matched"),
        )
        self.assertEqual(self.store.detect_delivery_zone(51, 58.5), (None, "outside"))
        self.assertEqual(self.store.detect_delivery_zone(49, 58.5), (None, "ambiguous"))

        order_id = self.create_order()
        self.store.add_courier("Курьер", "+7 911 111-11-11")
        self.store.update_order_assignment(
            order_id,
            "+7 911 111-11-11",
            zone["id"],
        )
        saved = self.store.get_order(order_id)
        self.assertEqual(saved["zone_name"], "Центр")
        self.assertEqual(saved["zone_source"], "manual")
        self.assertEqual(saved["courier_name"], "Курьер")
        self.assertEqual(saved["status"], "Взят курьером")

    def test_zone_match_becomes_ambiguous_when_polygons_overlap(self):
        self.store.replace_delivery_zones(
            [
                {
                    "name": name,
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
                for name in ("Центр", "Север")
            ]
        )

        self.assertEqual(self.store.detect_delivery_zone(49.5, 58.5), (None, "ambiguous"))

    def test_polygon_holes_are_excluded_and_invalid_geometry_is_rejected(self):
        zone = {
            "name": "Парк",
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [
                        [49.0, 58.0],
                        [50.0, 58.0],
                        [50.0, 59.0],
                        [49.0, 59.0],
                    ],
                    [
                        [49.4, 58.4],
                        [49.6, 58.4],
                        [49.6, 58.6],
                        [49.4, 58.6],
                    ],
                ],
            },
        }
        self.store.replace_delivery_zones([zone])
        self.assertEqual(self.store.detect_delivery_zone(49.2, 58.2)[1], "matched")
        self.assertEqual(self.store.detect_delivery_zone(49.5, 58.5), (None, "outside"))

        zone["geometry"] = {"type": "Point", "coordinates": [49.5, 58.5]}
        with self.assertRaisesRegex(ValueError, "GeoJSON Polygon"):
            self.store.replace_delivery_zones([zone])
        self.assertEqual(len(self.store.list_delivery_zones()), 1)

    def test_courier_status_updates_are_sequential_and_bound_to_linked_account(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 12345, 67890, "courier")
        order_id = self.create_order()
        self.store.assign_courier(order_id, "+7 911 111-11-11")

        with self.assertRaisesRegex(ValueError, "не назначен вашему аккаунту"):
            self.store.set_courier_order_status(
                order_id, 12345, 99999, "Доставляется"
            )

        in_transit = self.store.set_courier_order_status(
            order_id, 12345, 67890, "Доставляется"
        )
        self.assertTrue(in_transit["changed"])
        self.assertEqual(in_transit["order"]["status"], "Доставляется")
        delivered = self.store.set_courier_order_status(
            order_id, 12345, 67890, "Доставлен"
        )
        self.assertTrue(delivered["changed"])
        self.assertEqual(delivered["order"]["status"], "Доставлен")
        self.assertIsNotNone(delivered["order"]["delivered_at"])
        self.assertFalse(
            self.store.set_courier_order_status(
                order_id, 12345, 67890, "Доставлен"
            )["changed"]
        )
        self.assertEqual(self.store.list_orders(date(2026, 11, 27)), [])

    def test_couriers_can_be_assigned_to_multiple_zones(self):
        zones = self.store.replace_delivery_zones(
            [
                {
                    "name": name,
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
                for name in ("Центр", "Север")
            ]
        )
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        another_courier_id = self.store.add_courier(
            "Второй курьер",
            "+7 922 222-22-22",
        )

        self.store.set_zone_couriers(zones[0]["id"], [courier_id, another_courier_id])
        self.store.set_zone_couriers(zones[1]["id"], [courier_id])

        couriers = {
            courier["id"]: courier for courier in self.store.list_couriers()
        }
        self.assertEqual(
            set(couriers[courier_id]["zone_ids"]),
            {zone["id"] for zone in zones},
        )
        zones_with_couriers = self.store.list_delivery_zones_with_couriers()
        self.assertEqual(
            {courier["id"] for courier in zones_with_couriers[0]["couriers"]},
            {courier_id, another_courier_id},
        )
        self.assertEqual(
            [courier["id"] for courier in zones_with_couriers[1]["couriers"]],
            [courier_id],
        )

        self.store.set_zone_couriers(zones[0]["id"], [another_courier_id])
        updated_couriers = {
            courier["id"]: courier for courier in self.store.list_couriers()
        }
        self.assertEqual(updated_couriers[courier_id]["zone_ids"], [zones[1]["id"]])
        self.assertEqual(
            updated_couriers[another_courier_id]["zone_ids"],
            [zones[0]["id"]],
        )
        updated_zones = self.store.list_delivery_zones_with_couriers()
        self.assertEqual(
            [courier["id"] for courier in updated_zones[0]["couriers"]],
            [another_courier_id],
        )

    def test_delivery_history_amounts_and_paid_status_are_persisted(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 12345, 67890, "courier")
        order_id = self.create_order()
        self.store.assign_courier(order_id, "+7 911 111-11-11")
        self.store.set_courier_order_status(
            order_id, 12345, 67890, "Доставляется"
        )
        self.store.set_courier_order_status(
            order_id, 12345, 67890, "Доставлен"
        )

        delivered_order = self.store.get_order(order_id)
        delivered_day = date.fromisoformat(delivered_order["delivered_at"][:10])
        history = self.store.list_courier_delivery_history(courier_id, delivered_day)
        self.assertEqual([row["id"] for row in history], [order_id])
        self.assertIsNone(history[0]["delivery_fee_kopecks"])
        self.assertEqual(history[0]["is_paid"], 0)
        self.assertEqual(
            self.store.list_courier_delivery_history(
                courier_id,
                delivered_day + timedelta(days=1),
            ),
            [],
        )

        with self.assertRaisesRegex(ValueError, "Сначала укажите"):
            self.store.set_courier_delivery_paid(order_id, courier_id, True)
        with self.assertRaises(ValueError):
            self.store.save_courier_delivery_amounts(
                courier_id,
                delivered_day,
                {order_id: -1},
            )

        self.store.save_courier_delivery_amounts(
            courier_id,
            delivered_day,
            {order_id: 12550},
        )
        self.store.set_courier_delivery_paid(order_id, courier_id, True)
        paid_order = self.store.list_courier_delivery_history(
            courier_id,
            delivered_day,
        )[0]
        self.assertEqual(paid_order["delivery_fee_kopecks"], 12550)
        self.assertEqual(paid_order["is_paid"], 1)
        self.assertIsNotNone(paid_order["paid_at"])

        with self.assertRaisesRegex(ValueError, "оплаченного"):
            self.store.save_courier_delivery_amounts(
                courier_id,
                delivered_day,
                {order_id: None},
            )
        self.store.set_courier_delivery_paid(order_id, courier_id, False)
        self.store.save_courier_delivery_amounts(
            courier_id,
            delivered_day,
            {order_id: None},
        )
        unpaid_order = self.store.list_courier_delivery_history(
            courier_id,
            delivered_day,
        )[0]
        self.assertIsNone(unpaid_order["delivery_fee_kopecks"])
        self.assertEqual(unpaid_order["is_paid"], 0)
        self.assertIsNone(unpaid_order["paid_at"])

    def test_required_order_data_and_duplicate_couriers_are_rejected(self):
        with self.assertRaises(ValueError):
            self.create_order(street_address=" ")

        self.store.add_courier("Курьер", "+7 911 111-11-11")
        with self.assertRaises(ValueError):
            self.store.add_courier("Другой курьер", "+7 911 111-11-11")

    def test_telegram_link_code_is_one_time_and_links_courier_chat(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)

        self.store.link_telegram_account(code, 12345, 67890, "courier_user")

        courier = self.store.get_courier_by_telegram_chat_id(12345)
        self.assertEqual(courier["name"], "Курьер")
        self.assertEqual(courier["telegram_user_id"], "67890")
        self.assertEqual(courier["telegram_username"], "courier_user")
        with self.assertRaisesRegex(ValueError, "не найден или уже использован"):
            self.store.link_telegram_account(code, 12345, 67890, "courier_user")

    def test_courier_orders_include_today_and_future_assignments(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 12345, 67890, "courier_user")

        today_order_id = self.create_order(order_date=date.today())
        future_order_id = self.create_order(
            order_date=date.today() + timedelta(days=1),
            recipient="Мария",
        )
        delivered_order_id = self.create_order(
            order_date=date.today(),
            recipient="Уже доставлен",
        )
        self.create_order(order_date=date.today() - timedelta(days=1))
        self.store.assign_courier(today_order_id, "+7 911 111-11-11")
        self.store.assign_courier(future_order_id, "+7 911 111-11-11")
        self.store.assign_courier(delivered_order_id, "+7 911 111-11-11")
        self.store.set_courier_order_status(
            delivered_order_id,
            12345,
            67890,
            "Доставляется",
        )
        self.store.set_courier_order_status(
            delivered_order_id,
            12345,
            67890,
            "Доставлен",
        )

        orders = self.store.list_current_orders_for_telegram(12345)

        self.assertEqual(
            [order["recipient"] for order in orders],
            ["Иван", "Мария"],
        )
        self.assertEqual(orders[0]["apartment"], "12")
        self.assertEqual(orders[0]["intercom"], "12К")

    def test_existing_courier_database_is_migrated_for_telegram_fields(self):
        legacy_database_path = Path(self.temp_dir.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy_database_path)) as connection:
            connection.execute(
                """
                CREATE TABLE couriers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    phone TEXT NOT NULL UNIQUE
                )
                """
            )

        migrated_store = OrderStore(
            legacy_database_path, passphrase=TEST_PASSPHRASE
        )
        courier_id = migrated_store.add_courier("Старый курьер", "+7 922 222-22-22")
        code = migrated_store.create_telegram_link_code(courier_id)
        migrated_store.link_telegram_account(code, 222, 333, None)

        self.assertEqual(
            migrated_store.get_courier_by_telegram_chat_id(222)["name"],
            "Старый курьер",
        )
        self.assertEqual(
            migrated_store.list_couriers()[0]["is_active"],
            1,
        )

    def test_existing_orders_are_migrated_without_losing_assignments(self):
        legacy_database_path = Path(self.temp_dir.name) / "legacy-orders.sqlite3"
        with closing(sqlite3.connect(legacy_database_path)) as connection:
            connection.executescript(
                """
                CREATE TABLE couriers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    phone TEXT NOT NULL UNIQUE
                );
                CREATE TABLE orders (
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
                    status TEXT NOT NULL DEFAULT 'Новый',
                    comment TEXT NOT NULL DEFAULT '',
                    courier_id INTEGER REFERENCES couriers(id)
                );
                INSERT INTO couriers (name, phone)
                VALUES ('Старый курьер', '+7 933 333-33-33');
                INSERT INTO orders (
                    order_no, recipient, phone, street_address, order_date,
                    courier_id
                ) VALUES (
                    'ORD-000001', 'Клиент', '+7 900 000-00-00', 'Ленина, 10',
                    '2026-11-27', 1
                );
                """
            )

        migrated_store = OrderStore(
            legacy_database_path, passphrase=TEST_PASSPHRASE
        )
        saved = migrated_store.list_orders(date(2026, 11, 27))[0]
        self.assertEqual(saved["status"], "Взят курьером")
        self.assertEqual(saved["courier_name"], "Старый курьер")
        self.assertIsNone(saved["zone_name"])
        with closing(sqlite3.connect(legacy_database_path)) as connection:
            order_pii = connection.execute(
                "SELECT recipient, phone, street_address FROM orders WHERE id = 1"
            ).fetchone()
            courier_pii = connection.execute(
                "SELECT name, phone, phone_lookup FROM couriers WHERE id = 1"
            ).fetchone()
        self.assertTrue(all(value.startswith("enc:v1:") for value in order_pii))
        self.assertTrue(
            all(value.startswith("enc:v1:") for value in courier_pii[:2])
        )
        self.assertTrue(courier_pii[2].startswith("hmac:v1:"))

    def test_six_digit_link_code_attempts_are_locked_after_five_failures(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.assertRegex(code, r"^[0-9]{6}$")

        for expected_attempt in range(1, 5):
            attempts, lockout = self.store.record_telegram_link_failure(12345)
            self.assertEqual(attempts, expected_attempt)
            self.assertIsNone(lockout)

        attempts, lockout = self.store.record_telegram_link_failure(12345)
        self.assertEqual(attempts, 5)
        self.assertGreaterEqual(lockout, 14)
        self.assertIsNotNone(self.store.telegram_link_lockout_remaining(12345))

        self.store.reset_telegram_link_attempts(12345)
        self.assertIsNone(self.store.telegram_link_lockout_remaining(12345))


if __name__ == "__main__":
    unittest.main()
