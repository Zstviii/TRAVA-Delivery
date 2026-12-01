import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from Module.order_storage import OrderStore
from Module.navigation_links import build_navigation_links
from Module.telegram_bot import TelegramBot

TEST_PASSPHRASE = "test-passphrase"


class TelegramBotTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = OrderStore(
            Path(self.temp_dir.name) / "orders.sqlite3",
            passphrase=TEST_PASSPHRASE,
        )
        for telegram_user_id in (12345, 67890, 99999, 11111, 22222, 333):
            self.store.record_privacy_consent(telegram_user_id, "v1")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_start_command_links_courier_and_shows_orders_keyboard(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.assertRegex(code, r"^[0-9]{6}$")
        on_linked = Mock()
        bot = TelegramBot("test-token", self.store, on_linked)
        start_update = {
            "message": {
                "chat": {"id": 12345, "type": "private"},
                "from": {"id": 12345, "username": "courier"},
                "text": "/start",
            }
        }
        code_update = {
            "message": {
                "chat": {"id": 12345, "type": "private"},
                "from": {"id": 12345, "username": "courier"},
                "text": code,
            }
        }

        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(start_update)
            self.assertIn("6-значный код", api_call.call_args.args[1]["text"])
            bot._handle_update(code_update)

        self.assertEqual(
            self.store.get_courier_by_telegram_chat_id(12345)["name"],
            "Курьер",
        )
        self.assertEqual(api_call.call_count, 2)
        self.assertEqual(api_call.call_args.args[0], "sendMessage")
        on_linked.assert_called_once_with()
        self.assertEqual(
            api_call.call_args.args[1]["reply_markup"]["keyboard"],
            [[{"text": "Заказы"}]],
        )

    def test_group_messages_are_ignored_without_a_reply(self):
        bot = TelegramBot("test-token", self.store)

        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(
                {
                    "message": {
                        "chat": {"id": -1001, "type": "group"},
                        "from": {"id": 12345},
                        "text": "hello",
                    }
                }
            )

        api_call.assert_not_called()

    def test_florist_ids_change_live_and_removed_users_lose_pending_sessions(self):
        bot = TelegramBot("test-token", self.store)
        bot.florist_telegram_ids = {"12345", "67890"}
        bot.florist_sessions["12345"] = {"step": "recipient", "data": {}}
        bot.florist_sessions["67890"] = {"step": "recipient", "data": {}}

        bot.set_florist_telegram_ids({"67890", "99999"})

        self.assertEqual(bot.florist_telegram_ids, {"67890", "99999"})
        self.assertNotIn("12345", bot.florist_sessions)
        self.assertIn("67890", bot.florist_sessions)

    def test_new_and_recent_florist_sessions_are_not_expired(self):
        bot = TelegramBot("test-token", self.store)
        bot.florist_telegram_ids = {"12345"}
        now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        update = {
            "message": {
                "chat": {"id": 12345, "type": "private"},
                "from": {"id": 12345},
                "text": "/neworder",
            }
        }

        with (
            patch.object(bot, "_api_call") as api_call,
            patch("Module.telegram_bot._utc_now", return_value=now),
        ):
            bot._handle_update(update)
            self.assertEqual(
                bot.florist_sessions["12345"]["last_activity"],
                now,
            )
            bot.florist_sessions["67890"] = {
                "step": "phone",
                "data": {"recipient": "Получатель"},
                "last_activity": now - timedelta(minutes=29),
            }
            api_call.reset_mock()
            bot._expire_florist_sessions(now)

        self.assertEqual(set(bot.florist_sessions), {"12345", "67890"})
        api_call.assert_not_called()

    def test_idle_florist_session_is_expired_and_notified(self):
        bot = TelegramBot("test-token", self.store)
        now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        bot.florist_sessions["12345"] = {
            "step": "phone",
            "data": {"recipient": "Получатель"},
            "last_activity": now - timedelta(minutes=31),
        }

        with patch.object(bot, "_api_call") as api_call:
            bot._expire_florist_sessions(now)

        self.assertNotIn("12345", bot.florist_sessions)
        api_call.assert_called_once_with(
            "sendMessage",
            {
                "chat_id": "12345",
                "text": (
                    "Время заполнения заказа истекло. Чтобы начать заново, "
                    "нажмите «Создать заказ» или отправьте /neworder."
                ),
            },
        )

    def test_florist_session_expires_at_30_minutes_of_inactivity(self):
        bot = TelegramBot("test-token", self.store)
        now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        bot.florist_sessions["12345"] = {
            "step": "phone",
            "data": {"recipient": "Получатель"},
            "last_activity": now - timedelta(minutes=30),
        }

        with patch.object(bot, "_api_call"):
            bot._expire_florist_sessions(now)

        self.assertNotIn("12345", bot.florist_sessions)

    def test_expiring_florist_session_does_not_remove_other_sessions(self):
        bot = TelegramBot("test-token", self.store)
        now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        bot.florist_sessions = {
            "12345": {
                "step": "phone",
                "data": {"recipient": "Устаревший"},
                "last_activity": now - timedelta(minutes=31),
            },
            "67890": {
                "step": "phone",
                "data": {"recipient": "Активный"},
                "last_activity": now - timedelta(minutes=5),
            },
        }

        with patch.object(bot, "_api_call"):
            bot._expire_florist_sessions(now)

        self.assertEqual(set(bot.florist_sessions), {"67890"})
        self.assertEqual(
            bot.florist_sessions["67890"]["data"]["recipient"],
            "Активный",
        )

    def test_polling_expires_idle_florist_sessions_without_new_messages(self):
        bot = TelegramBot("test-token", self.store)
        now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        bot.florist_sessions["12345"] = {
            "step": "phone",
            "data": {"recipient": "Получатель"},
            "last_activity": now - timedelta(minutes=31),
        }
        stop_event = threading.Event()

        def api_call(method, _payload=None):
            if method == "getMe":
                return {"username": "trava_bot"}
            if method == "getUpdates":
                stop_event.set()
                return []
            self.fail(f"Unexpected Telegram API method: {method}")

        with (
            patch.object(bot, "_api_call", side_effect=api_call),
            patch.object(bot, "_send_message") as send_message,
            patch("Module.telegram_bot._utc_now", return_value=now),
        ):
            bot.run(stop_event, Mock())

        self.assertNotIn("12345", bot.florist_sessions)
        send_message.assert_called_once()
        self.assertIn("истекло", send_message.call_args.args[1])

    def test_florist_message_refreshes_session_activity(self):
        bot = TelegramBot("test-token", self.store)
        bot.florist_telegram_ids = {"12345"}
        last_activity = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        current_time = last_activity + timedelta(minutes=29)
        bot.florist_sessions["12345"] = {
            "step": "recipient",
            "data": {},
            "last_activity": last_activity,
        }
        update = {
            "message": {
                "chat": {"id": 12345, "type": "private"},
                "from": {"id": 12345},
                "text": "Получатель",
            }
        }

        with (
            patch.object(bot, "_api_call"),
            patch("Module.telegram_bot._utc_now", return_value=current_time),
        ):
            bot._handle_update(update)

        self.assertEqual(
            bot.florist_sessions["12345"]["last_activity"],
            current_time,
        )

    def test_florist_command_refreshes_session_activity_before_dispatch(self):
        bot = TelegramBot("test-token", self.store)
        bot.florist_telegram_ids = {"12345"}
        last_activity = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        current_time = last_activity + timedelta(minutes=29)
        bot.florist_sessions["12345"] = {
            "step": "recipient",
            "data": {},
            "last_activity": last_activity,
        }
        update = {
            "message": {
                "chat": {"id": 12345, "type": "private"},
                "from": {"id": 12345},
                "text": "/privacy",
            }
        }

        with (
            patch.object(bot, "_api_call"),
            patch("Module.telegram_bot._utc_now", return_value=current_time),
        ):
            bot._handle_update(update)

        self.assertEqual(
            bot.florist_sessions["12345"]["last_activity"],
            current_time,
        )

    def test_expired_florist_can_start_a_new_order(self):
        bot = TelegramBot("test-token", self.store)
        bot.florist_telegram_ids = {"12345"}
        current_time = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        bot.florist_sessions["12345"] = {
            "step": "phone",
            "data": {"recipient": "Старые данные"},
            "last_activity": current_time - timedelta(minutes=31),
        }
        update = {
            "message": {
                "chat": {"id": 12345, "type": "private"},
                "from": {"id": 12345},
                "text": "/neworder",
            }
        }

        with (
            patch.object(bot, "_api_call") as api_call,
            patch("Module.telegram_bot._utc_now", return_value=current_time),
        ):
            bot._handle_update(update)

        session = bot.florist_sessions["12345"]
        self.assertEqual(session["step"], "customer_consent")
        self.assertEqual(session["data"], {})
        self.assertEqual(session["last_activity"], current_time)
        messages = [
            call.args[1]["text"]
            for call in api_call.call_args_list
            if call.args[0] == "sendMessage"
        ]
        self.assertTrue(any("истекло" in message for message in messages))
        self.assertTrue(any("получите согласие" in message for message in messages))
        self.assertEqual(self.store.list_orders(date.today()), [])

    def test_florist_can_cancel_an_active_order_form(self):
        bot = TelegramBot("test-token", self.store)
        bot.florist_telegram_ids = {"12345"}
        current_time = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        bot.florist_sessions["12345"] = {
            "step": "phone",
            "data": {"recipient": "Получатель"},
            "last_activity": current_time,
        }
        update = {
            "message": {
                "chat": {"id": 12345, "type": "private"},
                "from": {"id": 12345},
                "text": "/cancel",
            }
        }

        with (
            patch.object(bot, "_api_call") as api_call,
            patch("Module.telegram_bot._utc_now", return_value=current_time),
        ):
            bot._handle_update(update)

        self.assertNotIn("12345", bot.florist_sessions)
        self.assertIn("отменено", api_call.call_args.args[1]["text"])

    def test_unconsented_user_is_shown_privacy_notice_before_bot_actions(self):
        bot = TelegramBot("test-token", self.store)
        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(
                {
                    "message": {
                        "chat": {"id": 55555, "type": "private"},
                        "from": {"id": 55555},
                        "text": "/start",
                    }
                }
            )

        payload = api_call.call_args.args[1]
        self.assertIn("/privacy", payload["text"])
        self.assertEqual(
            payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
            "privacy:accept",
        )
        self.assertFalse(self.store.has_privacy_consent(55555, "v1"))

    def test_privacy_acceptance_is_recorded_and_delete_command_revokes_it(self):
        bot = TelegramBot("test-token", self.store)
        callback = {
            "callback_query": {
                "id": "privacy-accept",
                "from": {"id": 55555},
                "message": {
                    "message_id": 1,
                    "chat": {"id": 55555, "type": "private"},
                },
                "data": "privacy:accept",
            }
        }
        with patch.object(bot, "_api_call"):
            bot._handle_update(callback)

        self.assertTrue(self.store.has_privacy_consent(55555, "v1"))
        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(
                {
                    "message": {
                        "chat": {"id": 55555, "type": "private"},
                        "from": {"id": 55555},
                        "text": "/delete_my_data",
                    }
                }
            )

        self.assertFalse(self.store.has_privacy_consent(55555, "v1"))
        self.assertIn("отозвано", api_call.call_args.args[1]["text"])

    def test_delete_my_data_erases_linked_courier_personal_data(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 12345, 12345, "courier")
        order_id = self.store.create_order(
            recipient="Получатель",
            phone="+7 900 000-00-00",
            street_address="Ленина, 10",
            order_date=date.today(),
        )
        self.store.assign_courier(order_id, "+7 911 111-11-11")
        bot = TelegramBot("test-token", self.store)

        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(
                {
                    "message": {
                        "chat": {"id": 12345, "type": "private"},
                        "from": {"id": 12345},
                        "text": "/delete_my_data",
                    }
                }
            )

        courier = self.store.list_couriers(include_archived=True)[0]
        self.assertEqual(courier["name"], "Данные удалены")
        self.assertEqual(courier["phone"], "")
        self.assertIsNone(self.store.get_courier_by_telegram_chat_id(12345))
        order = self.store.get_order(order_id)
        self.assertEqual(order["status"], "Новый")
        self.assertIsNone(order["courier_id"])
        self.assertFalse(self.store.has_privacy_consent(12345, "v1"))
        self.assertIn("удалены", api_call.call_args.args[1]["text"])

    def test_florist_must_confirm_customer_consent_before_entering_order_data(self):
        bot = TelegramBot("test-token", self.store)
        bot.florist_telegram_ids = {"12345"}
        start = {
            "message": {
                "chat": {"id": 12345, "type": "private"},
                "from": {"id": 12345},
                "text": "/neworder",
            }
        }
        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(start)
            self.assertEqual(
                bot.florist_sessions["12345"]["step"],
                "customer_consent",
            )
            self.assertEqual(self.store.list_orders(date.today()), [])
            callback_message = {
                "message_id": 22,
                "chat": {"id": 12345, "type": "private"},
            }
            bot._handle_update(
                {
                    "callback_query": {
                        "id": "customer-consent",
                        "from": {"id": 12345},
                        "message": callback_message,
                        "data": "florist:customer_consent",
                    }
                }
            )

        self.assertEqual(bot.florist_sessions["12345"]["step"], "recipient")
        self.assertIn("Введите имя", api_call.call_args.args[1]["text"])

    def test_orders_button_only_returns_orders_assigned_to_linked_courier(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 12345, 12345, "courier")
        order_id = self.store.create_order(
            recipient="Получатель",
            phone="+7 900 000-00-00",
            street_address="Ленина, 10",
            floor="2",
            apartment="15",
            order_date=date.today(),
            delivery_time="12:30",
            comment="Позвонить",
        )
        self.store.assign_courier(order_id, "+7 911 111-11-11")
        other_courier_id = self.store.add_courier(
            "Другой курьер",
            "+7 922 222-22-22",
        )
        other_code = self.store.create_telegram_link_code(other_courier_id)
        self.store.link_telegram_account(other_code, 67890, 67890, "other")
        other_order_id = self.store.create_order(
            recipient="Чужой получатель",
            phone="+7 999 999-99-99",
            street_address="Московская, 1",
            order_date=date.today(),
        )
        self.store.assign_courier(other_order_id, "+7 922 222-22-22")
        bot = TelegramBot("test-token", self.store)

        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(
                {
                    "message": {
                        "chat": {"id": 12345, "type": "private"},
                        "from": {"id": 12345},
                        "text": "Заказы",
                    }
                }
            )

        self.assertEqual(api_call.call_count, 1)
        payload = api_call.call_args.args[1]
        self.assertIn("Актуальные заказы", payload["text"])
        self.assertEqual(
            payload["reply_markup"]["inline_keyboard"],
            [
                [
                    {
                        "text": "Ленина, 10 · Взят курьером",
                        "callback_data": f"order:{order_id}:view",
                    }
                ]
            ],
        )
        self.assertNotIn("Чужой получатель", str(payload))

    def test_order_address_button_text_respects_telegram_limit(self):
        markup = TelegramBot._orders_keyboard(
            [
                {
                    "id": 123,
                    "order_no": "ORD-000123",
                    "street_address": "Улица " * 20,
                    "status": "Доставляется",
                }
            ]
        )

        button = markup["inline_keyboard"][0][0]
        self.assertLessEqual(len(button["text"]), 64)
        self.assertTrue(button["text"].endswith(" · Доставляется"))

    def test_order_message_formats_delivery_time_range(self):
        order_id = self.store.create_order(
            recipient="Получатель",
            phone="+7 900 000-00-00",
            street_address="Ленина, 10",
            order_date=date.today(),
            delivery_time="10:00",
            delivery_time_end="12:30",
        )
        order = self.store.get_order(order_id)

        self.assertIn(
            f"Дата и время: {date.today().isoformat()} 10:00–12:30",
            TelegramBot._format_order(order),
        )

    def test_assignment_sends_order_details_and_navigation_buttons_to_linked_courier(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 12345, 12345, "courier")
        order_id = self.store.create_order(
            recipient="Получатель",
            phone="+7 900 000-00-00",
            street_address="Ленина, 10",
            order_date=date.today(),
        )
        self.store.assign_courier(order_id, "+7 911 111-11-11")
        bot = TelegramBot("test-token", self.store)

        with patch.object(bot, "_api_call_using_session") as api_call:
            sent = bot.send_order_assignment(order_id)

        self.assertTrue(sent)
        self.assertEqual(api_call.call_args.args[1], "sendMessage")
        payload = api_call.call_args.args[2]
        self.assertEqual(payload["chat_id"], "12345")
        self.assertIn("Адрес: Кировская область, Киров, Ленина, 10", payload["text"])
        self.assertEqual(
            [button["text"] for row in payload["reply_markup"]["inline_keyboard"][:2]
             for button in row],
            ["2ГИС", "Google Maps", "Яндекс.Навигатор"],
        )

    def test_assignment_is_not_sent_when_courier_has_not_linked_telegram(self):
        self.store.add_courier("Курьер", "+7 911 111-11-11")
        order_id = self.store.create_order(
            recipient="Получатель",
            phone="+7 900 000-00-00",
            street_address="Ленина, 10",
            order_date=date.today(),
        )
        self.store.assign_courier(order_id, "+7 911 111-11-11")
        bot = TelegramBot("test-token", self.store)

        with patch.object(bot, "_api_call_using_session") as api_call:
            sent = bot.send_order_assignment(order_id)

        self.assertFalse(sent)
        api_call.assert_not_called()

    def test_order_address_button_opens_details_and_returns_to_inline_list(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 12345, 12345, "courier")
        order_id = self.store.create_order(
            recipient="Получатель",
            phone="+7 900 000-00-00",
            street_address="Ленина, 10",
            latitude=58.601654,
            longitude=49.614905,
            floor="2",
            apartment="15",
            order_date=date.today(),
            delivery_time="12:30",
            comment="Позвонить",
        )
        self.store.assign_courier(order_id, "+7 911 111-11-11")
        bot = TelegramBot("test-token", self.store)
        listed_order = self.store.list_current_orders_for_telegram(12345)[0]
        list_message = {
            "message_id": 88,
            "chat": {"id": 12345},
            "text": "Актуальные заказы для Курьер:",
            "reply_markup": bot._orders_keyboard([listed_order]),
        }

        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(
                {
                    "callback_query": {
                        "id": "view-order",
                        "from": {"id": 12345},
                        "message": list_message,
                        "data": f"order:{order_id}:view",
                    }
                }
            )

        detail_edit = api_call.call_args_list[1].args[1]
        self.assertEqual(api_call.call_args_list[1].args[0], "editMessageText")
        self.assertIn("Квартира: 15", detail_edit["text"])
        self.assertIn("Комментарий: Позвонить", detail_edit["text"])
        navigation_links = build_navigation_links(self.store.get_order(order_id))
        self.assertEqual(
            detail_edit["reply_markup"]["inline_keyboard"],
            [
                [
                    {"text": "2ГИС", "url": navigation_links["2ГИС"]},
                    {
                        "text": "Google Maps",
                        "url": navigation_links["Google Maps"],
                    },
                ],
                [
                    {
                        "text": "Яндекс.Навигатор",
                        "url": navigation_links["Яндекс.Навигатор"],
                    }
                ],
                [
                    {
                        "text": "Доставляется",
                        "callback_data": f"order:{order_id}:in_transit",
                    }
                ],
                [{"text": "← К заказам", "callback_data": "orders:list"}],
            ],
        )

        detail_message = {
            **list_message,
            "text": detail_edit["text"],
            "reply_markup": detail_edit["reply_markup"],
        }
        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(
                {
                    "callback_query": {
                        "id": "back-to-orders",
                        "from": {"id": 12345},
                        "message": detail_message,
                        "data": "orders:list",
                    }
                }
            )

        list_edit = api_call.call_args_list[1].args[1]
        self.assertEqual(api_call.call_args_list[1].args[0], "editMessageText")
        self.assertIn("Актуальные заказы", list_edit["text"])
        self.assertEqual(
            list_edit["reply_markup"]["inline_keyboard"][0][0]["text"],
            "Ленина, 10 · Взят курьером",
        )

    def test_order_status_buttons_update_order_and_edit_the_existing_message(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 12345, 12345, "courier")
        order_id = self.store.create_order(
            recipient="Получатель",
            phone="+7 900 000-00-00",
            street_address="Ленина, 10",
            order_date=date.today(),
        )
        self.store.assign_courier(order_id, "+7 911 111-11-11")
        on_order_updated = Mock()
        bot = TelegramBot(
            "test-token",
            self.store,
            on_order_updated=on_order_updated,
        )
        original_order = self.store.get_order(order_id)
        original_message = {
            "message_id": 88,
            "chat": {"id": 12345},
            "text": bot._format_order(original_order),
            "reply_markup": bot._order_keyboard(original_order),
        }

        transit_update = {
            "callback_query": {
                "id": "callback-1",
                "from": {"id": 12345},
                "message": original_message,
                "data": f"order:{order_id}:in_transit",
            }
        }
        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(transit_update)

        self.assertEqual(api_call.call_args_list[0].args[0], "answerCallbackQuery")
        edited_message = api_call.call_args_list[1].args[1]
        self.assertEqual(api_call.call_args_list[1].args[0], "editMessageText")
        self.assertEqual(edited_message["message_id"], 88)
        self.assertIn("Статус: Доставляется", edited_message["text"])
        self.assertEqual(
            edited_message["reply_markup"]["inline_keyboard"][-2][0]["text"],
            "Доставлен",
        )
        self.assertEqual(
            self.store.get_order(order_id)["status"],
            "Доставляется",
        )
        on_order_updated.assert_called_once_with()

        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(
                {
                    "callback_query": {
                        "id": "callback-retry",
                        "from": {"id": 12345},
                        "message": original_message,
                        "data": f"order:{order_id}:in_transit",
                    }
                }
            )
        self.assertEqual(api_call.call_args_list[1].args[0], "editMessageText")
        self.assertEqual(
            api_call.call_args_list[1].args[1]["reply_markup"]["inline_keyboard"][-2][
                0
            ]["text"],
            "Доставлен",
        )
        on_order_updated.assert_called_once_with()

        transit_order = self.store.get_order(order_id)
        delivered_update = {
            "callback_query": {
                "id": "callback-2",
                "from": {"id": 12345},
                "message": {
                    "message_id": 88,
                    "chat": {"id": 12345},
                    "text": bot._format_order(transit_order),
                    "reply_markup": bot._order_keyboard(transit_order),
                },
                "data": f"order:{order_id}:delivered",
            }
        }
        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(delivered_update)

        self.assertIn("Статус: Доставлен", api_call.call_args_list[1].args[1]["text"])
        self.assertEqual(
            api_call.call_args_list[1].args[1]["reply_markup"],
            {
                "inline_keyboard": [
                    [
                        {
                            "text": "2ГИС",
                            "url": build_navigation_links(
                                self.store.get_order(order_id)
                            )["2ГИС"],
                        },
                        {
                            "text": "Google Maps",
                            "url": build_navigation_links(
                                self.store.get_order(order_id)
                            )["Google Maps"],
                        },
                    ],
                    [
                        {
                            "text": "Яндекс.Навигатор",
                            "url": build_navigation_links(
                                self.store.get_order(order_id)
                            )["Яндекс.Навигатор"],
                        }
                    ],
                    [{"text": "← К заказам", "callback_data": "orders:list"}]
                ]
            },
        )
        self.assertEqual(self.store.get_order(order_id)["status"], "Доставлен")

    def test_order_status_callback_rejects_another_telegram_account(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 12345, 12345, "courier")
        order_id = self.store.create_order(
            recipient="Получатель",
            phone="+7 900 000-00-00",
            street_address="Ленина, 10",
            order_date=date.today(),
        )
        self.store.assign_courier(order_id, "+7 911 111-11-11")
        bot = TelegramBot("test-token", self.store)

        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(
                {
                    "callback_query": {
                        "id": "callback-1",
                        "from": {"id": 99999},
                        "message": {"message_id": 88, "chat": {"id": 67890}},
                        "data": f"order:{order_id}:in_transit",
                    }
                }
            )

        self.assertEqual(self.store.get_order(order_id)["status"], "Взят курьером")
        self.assertEqual(api_call.call_args.args[0], "answerCallbackQuery")
        self.assertIn("не назначен", api_call.call_args.args[1]["text"])

    def test_order_view_button_rejects_another_telegram_user(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 12345, 12345, "courier")
        order_id = self.store.create_order(
            recipient="Получатель",
            phone="+7 900 000-00-00",
            street_address="Ленина, 10",
            order_date=date.today(),
        )
        self.store.assign_courier(order_id, "+7 911 111-11-11")
        bot = TelegramBot("test-token", self.store)

        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(
                {
                    "callback_query": {
                        "id": "view-order",
                        "from": {"id": 99999},
                        "message": {
                            "message_id": 88,
                            "chat": {"id": 12345},
                        },
                        "data": f"order:{order_id}:view",
                    }
                }
            )

        self.assertEqual(api_call.call_count, 1)
        self.assertEqual(api_call.call_args.args[0], "answerCallbackQuery")
        self.assertIn("не назначен", api_call.call_args.args[1]["text"])

    def test_linking_from_group_chat_is_rejected(self):
        bot = TelegramBot("test-token", self.store)
        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(
                {
                    "message": {
                        "chat": {"id": -100, "type": "group"},
                        "from": {"id": 12345},
                        "text": "/start 12345678",
                    }
                }
            )

        api_call.assert_not_called()


    def test_allowed_florist_creates_order_in_local_database(self):
        bot = TelegramBot("test-token", self.store)
        bot.florist_telegram_ids = {"12345"}
        messages = [
            "Получатель", "+7 900 000-00-00",
            "Ленина, 10", "-", "12:30", "2", "15", "123", "Позвонить"
        ]
        with patch.object(bot, "_api_call") as api_call, patch(
            "Module.address_lookup.DadataAPI.check_address",
            return_value={"address": "Киров, Ленина, 10", "geo_lat": None, "geo_lon": None},
        ) as check_address:
            bot._handle_update({
                "message": {
                    "chat": {"id": 12345, "type": "private"},
                    "from": {"id": 12345},
                    "text": "Создать заказ",
                }
            })
            bot._handle_update({
                "callback_query": {
                    "id": "customer-consent",
                    "from": {"id": 12345},
                    "message": {
                        "message_id": 76,
                        "chat": {"id": 12345, "type": "private"},
                    },
                    "data": "florist:customer_consent",
                }
            })
            for text in messages:
                bot._handle_update({
                    "message": {
                        "chat": {"id": 12345, "type": "private"},
                        "from": {"id": 12345},
                        "text": text,
                    }
                })

            preview = api_call.call_args.args[1]
            self.assertIn("Проверьте заказ", preview["text"])
            self.assertIn("\nТелефон:", preview["text"])
            self.assertNotIn("\\nТелефон:", preview["text"])
            check_address.assert_called_once_with(
                "Кировская область, Киров, Ленина, 10"
            )
            self.assertEqual(
                preview["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
                "florist:create",
            )
            bot._handle_update({
                "callback_query": {
                    "id": "save-order",
                    "from": {"id": 12345},
                    "message": {"message_id": 77, "chat": {"id": 12345}},
                    "data": "florist:create",
                }
            })

        orders = self.store.list_orders(date.today())
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["recipient"], "Получатель")
        self.assertEqual(orders[0]["street_address"], "Киров, Ленина, 10")
        self.assertEqual(orders[0]["order_no"], "ORD-000001")
        self.assertNotIn("12345", bot.florist_sessions)

    def test_florist_can_create_order_with_delivery_time_interval(self):
        bot = TelegramBot("test-token", self.store)
        bot.florist_telegram_ids = {"12345"}
        messages = [
            "Получатель",
            "+7 900 000-00-00",
            "Ленина, 10",
            "-",
            "10:10 11:11",
            "-",
            "-",
            "-",
            "-",
        ]
        with patch.object(bot, "_api_call") as api_call, patch(
            "Module.address_lookup.DadataAPI.check_address",
            return_value={
                "address": "Киров, Ленина, 10",
                "geo_lat": "58.60",
                "geo_lon": "49.66",
                "qc_geo": 0,
            },
        ), patch.object(
            self.store,
            "detect_delivery_zone",
            return_value=(None, "outside"),
        ):
            bot._handle_update(
                {
                    "message": {
                        "chat": {"id": 12345, "type": "private"},
                        "from": {"id": 12345},
                        "text": "Создать заказ",
                    }
                }
            )
            bot._handle_update(
                {
                    "callback_query": {
                        "id": "customer-consent",
                        "from": {"id": 12345},
                        "message": {
                            "message_id": 76,
                            "chat": {"id": 12345, "type": "private"},
                        },
                        "data": "florist:customer_consent",
                    }
                }
            )
            for text in messages:
                bot._handle_update(
                    {
                        "message": {
                            "chat": {"id": 12345, "type": "private"},
                            "from": {"id": 12345},
                            "text": text,
                        }
                    }
                )

            preview = api_call.call_args.args[1]["text"]
            self.assertIn("Время доставки: 10:10–11:11", preview)
            self.assertIn("Адрес вне настроенных зон", preview)
            bot._handle_update(
                {
                    "callback_query": {
                        "id": "save-order",
                        "from": {"id": 12345},
                        "message": {
                            "message_id": 77,
                            "chat": {"id": 12345},
                        },
                        "data": "florist:create",
                    }
                }
            )

        order = self.store.list_orders(date.today())[0]
        self.assertEqual(order["delivery_time"], "10:10")
        self.assertEqual(order["delivery_time_end"], "11:11")

    def test_florist_menu_includes_unassigned_orders_button(self):
        bot = TelegramBot("test-token", self.store)
        bot.florist_telegram_ids = {"12345"}

        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(
                {
                    "message": {
                        "chat": {"id": 12345, "type": "private"},
                        "from": {"id": 12345},
                        "text": "/start",
                    }
                }
            )

        self.assertEqual(
            api_call.call_args.args[1]["reply_markup"]["keyboard"],
            [[{"text": "Заказы"}], [{"text": "Создать заказ"}]],
        )

    def test_florist_sees_only_unassigned_orders_and_can_assign_one_to_courier(self):
        courier_id = self.store.add_courier("Курьер", "+7 911 111-11-11")
        code = self.store.create_telegram_link_code(courier_id)
        self.store.link_telegram_account(code, 67890, 67890, "courier")
        unassigned_id = self.store.create_order(
            recipient="Получатель",
            phone="+7 900 000-00-00",
            street_address="Ленина, 10",
            order_date=date.today(),
        )
        assigned_id = self.store.create_order(
            recipient="Другой получатель",
            phone="+7 900 000-00-01",
            street_address="Московская, 1",
            order_date=date.today(),
        )
        self.store.assign_courier(assigned_id, "+7 911 111-11-11")
        on_order_updated = Mock()
        bot = TelegramBot(
            "test-token",
            self.store,
            on_order_updated=on_order_updated,
        )
        bot.florist_telegram_ids = {"12345"}

        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update(
                {
                    "message": {
                        "chat": {"id": 12345, "type": "private"},
                        "from": {"id": 12345},
                        "text": "Заказы",
                    }
                }
            )

        list_payload = api_call.call_args.args[1]
        self.assertIn("неназначенный заказ", list_payload["text"])
        self.assertEqual(
            list_payload["reply_markup"]["inline_keyboard"][0][0][
                "callback_data"
            ],
            f"florist:order:{unassigned_id}",
        )
        self.assertNotIn(f"florist:order:{assigned_id}", str(list_payload))

        with (
            patch.object(bot, "_api_call") as api_call,
            patch.object(bot, "_api_call_using_session") as courier_api_call,
        ):
            bot._handle_update(
                {
                    "callback_query": {
                        "id": "select-order",
                        "from": {"id": 12345},
                        "message": {
                            "message_id": 88,
                            "chat": {"id": 12345},
                        },
                        "data": f"florist:order:{unassigned_id}",
                    }
                }
            )
            order_markup = api_call.call_args_list[1].args[1]["reply_markup"]
            self.assertEqual(
                order_markup["inline_keyboard"][0][0]["callback_data"],
                f"florist:assign:{unassigned_id}:{courier_id}",
            )

            api_call.reset_mock()
            bot._handle_update(
                {
                    "callback_query": {
                        "id": "select-courier",
                        "from": {"id": 12345},
                        "message": {
                            "message_id": 88,
                            "chat": {"id": 12345},
                        },
                        "data": f"florist:assign:{unassigned_id}:{courier_id}",
                    }
                }
            )

        saved = self.store.get_order(unassigned_id)
        self.assertEqual(saved["courier_id"], courier_id)
        self.assertEqual(saved["status"], "Взят курьером")
        self.assertEqual(courier_api_call.call_args.args[1], "sendMessage")
        self.assertEqual(courier_api_call.call_args.args[2]["chat_id"], "67890")
        self.assertIn("Ленина, 10", courier_api_call.call_args.args[2]["text"])
        self.assertEqual(
            api_call.call_args_list[1].args[1]["text"],
            "Заказ назначен курьеру Курьер.",
        )
        on_order_updated.assert_called_once_with()

    def test_telegram_user_not_in_florist_ids_cannot_create_orders(self):
        bot = TelegramBot("test-token", self.store)
        bot.florist_telegram_ids = {"11111"}
        with patch.object(bot, "_api_call") as api_call:
            bot._handle_update({
                "message": {
                    "chat": {"id": 22222, "type": "private"},
                    "from": {"id": 22222},
                    "text": "Создать заказ",
                }
            })
        self.assertIn("подключить аккаунт", api_call.call_args.args[1]["text"])
        self.assertEqual(self.store.list_orders(date.today()), [])


if __name__ == "__main__":
    unittest.main()
