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

    def test_new_store_can_run_without_database_passphrase(self):
        plaintext_path = Path(self.temp_dir.name) / "plaintext.sqlite3"
        store = OrderStore(plaintext_path)
        order_id = store.create_order(
            recipient="Без шифрования",
            phone="+7 900 000-00-01",
            street_address="Мира, 1",
            order_date=date.today(),
        )
        self.assertEqual(store.get_order(order_id)["recipient"], "Без шифрования")
        self.assertFalse(OrderStore.has_encryption_metadata(plaintext_path))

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

    def test_unpaid_courier_history_groups_past_deliveries_and_missing_amounts(self):
        courier_id = self.store.add_courier(
            "Курьер", "+7 911 111-11-11"
        )
        previous_day = date.today() - timedelta(days=1)
        first_order = self.create_order(order_date=previous_day)
        second_order = self.create_order(order_date=previous_day)
        self.store.assign_courier(first_order, "+7 911 111-11-11")
        self.store.assign_courier(second_order, "+7 911 111-11-11")
        for order_id in (first_order, second_order):
            self.store.set_order_status_for_courier(
                order_id, courier_id, "Доставляется"
            )
            self.store.set_order_status_for_courier(
                order_id, courier_id, "Доставлен"
            )
        self.store.save_courier_delivery_amounts(
            courier_id, previous_day, {first_order: 125_50}
        )

        history = self.store.list_courier_unpaid_history(courier_id, date.today())

        self.assertEqual(
            history,
            [{
                "order_date": previous_day.isoformat(),
                "unpaid_orders": 2,
                "missing_amounts": 1,
                "unpaid_total": 12_550,
            }],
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


    def test_required_order_data_and_duplicate_couriers_are_rejected(self):
        with self.assertRaises(ValueError):
            self.create_order(street_address=" ")

        self.store.add_courier("Курьер", "+7 911 111-11-11")
        with self.assertRaises(ValueError):
            self.store.add_courier("Другой курьер", "+7 911 111-11-11")







if __name__ == "__main__":
    unittest.main()
