import queue
import sqlite3
import threading
import unittest
from concurrent.futures import Future
from datetime import date
from unittest.mock import Mock, patch

from app import App


class LocalOrderLoadingTests(unittest.TestCase):
    def test_loaded_couriers_are_rendered_after_background_order_load(self):
        app = Mock()
        app._orders_load_generation = 3
        app.orders = []
        app.couriers = []
        app._orders_table_needs_render = True

        App._apply_loaded_orders(
            app,
            3,
            [],
            {"total": 0, "delivered": 0},
            [{"id": 1, "name": "Курьер"}],
        )

        app._search_orders.assert_called_once_with()
        app._render_couriers_table.assert_called_once_with()

    def test_zone_assigned_couriers_are_first_in_order_courier_choices(self):
        app = App.__new__(App)
        app.couriers = [
            {"id": 1, "name": "Алексей", "phone": "+7 900 000-00-01", "zone_ids": []},
            {
                "id": 2,
                "name": "Степан",
                "phone": "+7 900 000-00-02",
                "zone_ids": [7],
            },
        ]

        values, options = App._courier_choices_for_order(app, {"zone_id": 7})

        self.assertEqual(values[0], "Степан · зона")
        self.assertEqual(values[-1], "— Не назначен —")
        self.assertEqual(options["Степан · зона"], "+7 900 000-00-02")

    def test_archived_courier_is_only_available_for_its_existing_order(self):
        app = App.__new__(App)
        app.couriers = [
            {
                "id": 1,
                "name": "Активный",
                "phone": "+7 900 000-00-01",
                "zone_ids": [],
                "is_active": 1,
            },
            {
                "id": 2,
                "name": "Архивный",
                "phone": "+7 900 000-00-02",
                "zone_ids": [],
                "is_active": 0,
            },
        ]

        new_order_values, _ = App._courier_choices_for_order(
            app, {"zone_id": None}
        )
        existing_order_values, options = App._courier_choices_for_order(
            app,
            {
                "zone_id": None,
                "courier_phone": "+7 900 000-00-02",
            },
        )

        self.assertNotIn("Архивный", " ".join(new_order_values))
        self.assertIn("Архивный · архив", existing_order_values)
        self.assertEqual(
            options["Архивный · архив"],
            "+7 900 000-00-02",
        )

    def test_payment_amount_parser_supports_decimal_comma_and_currency_precision(self):
        self.assertIsNone(App._parse_payment_amount(""))
        self.assertEqual(App._parse_payment_amount("1 234,5"), 123450)
        self.assertEqual(App._format_payment_amount(123450), "1 234,50")

        for value in ("-1", "12,345", "1 0000000"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                App._parse_payment_amount(value)

    def test_orders_load_from_local_store_for_selected_day(self):
        selected_day = date(2026, 11, 27)
        store = Mock()
        store.list_orders.return_value = [{"id": 1, "order_no": "ORD-000001"}]
        store.get_order_counts.return_value = {"total": 1, "delivered": 0}
        store.list_couriers.return_value = []
        app = App.__new__(App)
        app.order_store = store
        app.selected_date = selected_day
        app.orders = []
        app.couriers = []
        app._orders_load_generation = 0
        app._orders_load_future = None
        app.order_search_entry = Mock()
        app.order_search_entry.get.return_value = ""
        app.total_orders_count_label = Mock()
        app.delivered_orders_count_label = Mock()
        app._orders_table_needs_render = True
        app._background_ui_updates = queue.SimpleQueue()
        app.telegram_stop_event = threading.Event()
        app.after = Mock()
        app._background_executor = Mock()
        submitted_work = {}

        def capture_work(target, *args):
            submitted_work["work"] = lambda: target(*args)

        app._background_executor.submit.side_effect = capture_work

        with (
            patch.object(App, "_show_orders_state"),
            patch.object(App, "_set_database_status"),
            patch.object(App, "_search_orders") as render,
            patch.object(App, "_render_couriers_table") as render_couriers,
        ):
            App.load_orders(app)
            store.list_orders.assert_not_called()
            submitted_work["work"]()
            App._process_background_ui_updates(app)

        store.list_orders.assert_called_once_with(selected_day)
        store.get_order_counts.assert_called_once_with(selected_day)
        store.list_couriers.assert_called_once_with(include_archived=True)
        app.total_orders_count_label.configure.assert_called_once_with(
            text="Всего: 1"
        )
        app.delivered_orders_count_label.configure.assert_called_once_with(
            text="Доставлено: 0"
        )
        render.assert_called_once_with()
        render_couriers.assert_called_once_with()
        self.assertEqual(len(app.orders), 1)

    def test_refresh_skips_table_rebuild_when_order_data_is_unchanged(self):
        orders = [{"id": 1, "order_no": "ORD-000001"}]
        couriers = [{"id": 1, "name": "Курьер"}]
        store = Mock()
        store.list_orders.return_value = orders
        store.get_order_counts.return_value = {"total": 1, "delivered": 0}
        store.list_couriers.return_value = couriers
        app = App.__new__(App)
        app.order_store = store
        app.database_error = None
        app.selected_date = date(2026, 11, 27)
        app.orders = orders.copy()
        app.couriers = couriers.copy()
        app._orders_load_generation = 0
        app._orders_load_future = None
        app._orders_table_needs_render = False
        app._background_ui_updates = queue.SimpleQueue()
        app.telegram_stop_event = threading.Event()
        app.after = Mock()
        app._background_executor = Mock()
        submitted_work = {}

        def capture_work(target, *args):
            submitted_work["work"] = lambda: target(*args)

        app._background_executor.submit.side_effect = capture_work
        app.total_orders_count_label = Mock()
        app.delivered_orders_count_label = Mock()
        app._set_database_status = Mock()

        with (
            patch.object(App, "_search_orders") as render,
            patch.object(App, "_show_orders_state") as show_state,
        ):
            App.load_orders(app)
            submitted_work["work"]()
            App._process_background_ui_updates(app)

        render.assert_not_called()
        show_state.assert_not_called()
        self.assertEqual(app.orders, [{"id": 1, "order_no": "ORD-000001"}])

    def test_stale_order_load_result_does_not_replace_newer_date(self):
        app = App.__new__(App)
        app._orders_load_generation = 2
        app.orders = [{"id": 2, "order_no": "ORD-000002"}]
        app.couriers = []
        app.total_orders_count_label = Mock()
        app.delivered_orders_count_label = Mock()
        app._set_database_status = Mock()
        app._search_orders = Mock()

        App._apply_loaded_orders(
            app,
            1,
            [{"id": 1, "order_no": "ORD-000001"}],
            {"total": 1, "delivered": 0},
            [],
        )

        self.assertEqual(app.orders, [{"id": 2, "order_no": "ORD-000002"}])
        app.total_orders_count_label.configure.assert_not_called()
        app._search_orders.assert_not_called()

    def test_selecting_date_restores_focus_after_closing_calendar(self):
        selected_day = date(2026, 11, 27)
        app = App.__new__(App)
        app.date_picker_button = Mock()
        popup = Mock()
        popup.winfo_exists.return_value = True
        app._calendar_popup = popup
        app.after_idle = Mock()
        app.load_orders = Mock()

        App._select_date(app, selected_day)

        popup.destroy.assert_called_once_with()
        app.after_idle.assert_called_once_with(app.date_picker_button.focus_set)
        app.load_orders.assert_called_once_with(selected_day)

    def test_trackpad_scroll_event_moves_the_hovered_scrollable_frame(self):
        scrollable = Mock()
        scrollable._check_if_valid_scroll.return_value = True
        scrollable._parent_canvas.yview.return_value = (0.0, 0.5)
        app = App.__new__(App)
        app._scrollable_frames = [scrollable]
        event = Mock()
        event.delta = 2
        event.num = 0

        with patch("app.sys.platform", "darwin"):
            result = App._scroll_scrollable_frame(app, event)

        self.assertEqual(result, "break")
        scrollable._parent_canvas.yview_scroll.assert_called_once_with(-2, "units")

    def test_trackpad_scroll_targets_the_scrollable_frame_containing_event_widget(self):
        hidden_scrollable = Mock()
        hovered_scrollable = Mock()
        hidden_scrollable._check_if_valid_scroll.return_value = False
        hovered_scrollable._check_if_valid_scroll.return_value = True
        app = App.__new__(App)
        app._scrollable_frames = [hidden_scrollable, hovered_scrollable]
        event = Mock()

        self.assertIs(
            App._scrollable_frame_at_event(app, event),
            hovered_scrollable,
        )
        hovered_scrollable._check_if_valid_scroll.assert_called_once_with(
            event.widget
        )

    def test_deleting_order_requires_confirmation_and_refreshes_list(self):
        store = Mock()
        app = App.__new__(App)
        app.order_store = store
        app.database_error = None
        app._close_side_panel = Mock()
        app.load_orders = Mock()
        app._side_panel = object()
        app._run_background_task = Mock(
            side_effect=lambda task, on_success, _on_error: on_success(task())
        )

        with patch("app.messagebox.askyesno", return_value=True) as confirm:
            App._delete_order_permanently(app, 12, "ORD-000012")

        confirm.assert_called_once()
        store.delete_order.assert_called_once_with(12)
        app._close_side_panel.assert_called_once_with()
        app.load_orders.assert_called_once_with()

    def test_cancelled_order_deletion_does_not_change_data(self):
        store = Mock()
        app = App.__new__(App)
        app.order_store = store
        app.database_error = None
        app._close_side_panel = Mock()
        app.load_orders = Mock()
        app._side_panel = None

        with patch("app.messagebox.askyesno", return_value=False):
            App._delete_order_permanently(app, 12, "ORD-000012")

        store.delete_order.assert_not_called()
        app._close_side_panel.assert_not_called()
        app.load_orders.assert_not_called()

    def test_assignment_notification_is_sent_in_a_background_thread(self):
        app = App.__new__(App)
        app.telegram_bot = Mock()
        app.telegram_bot.send_order_assignment.return_value = True
        app._background_executor = Mock()

        with patch.object(app._background_executor, "submit") as submit:
            App._notify_courier_order_assignment(app, 42)

        submit.assert_called_once()
        submit.call_args.args[0]()
        app.telegram_bot.send_order_assignment.assert_called_once_with(42)

    def test_background_callbacks_queue_ui_updates_for_main_thread(self):
        app = App.__new__(App)
        app.telegram_stop_event = threading.Event()
        app._background_ui_updates = queue.SimpleQueue()
        app._set_telegram_status = Mock()
        app._refresh_couriers = Mock()
        app.load_orders = Mock()
        app.after = Mock()

        App._queue_telegram_status(app, "Telegram подключён", True)
        App._queue_courier_refresh(app)
        App._queue_order_refresh(app)

        app.after.assert_not_called()
        App._process_background_ui_updates(app)

        app._set_telegram_status.assert_called_once_with("Telegram подключён", True)
        app._refresh_couriers.assert_called_once_with()
        app.load_orders.assert_called_once_with()
        app.after.assert_called_once_with(
            30,
            App._process_background_ui_updates.__get__(app),
        )

    def test_background_task_applies_results_only_from_ui_update_queue(self):
        app = App.__new__(App)
        future = Future()
        app._background_executor = Mock()
        app._background_executor.submit.return_value = future
        app._background_ui_updates = queue.SimpleQueue()
        app.telegram_stop_event = threading.Event()
        app.after = Mock()
        on_success = Mock()
        on_error = Mock()

        App._run_background_task(
            app,
            lambda: "result",
            on_success,
            on_error,
        )
        future.set_result("result")

        on_success.assert_not_called()
        App._process_background_ui_updates(app)

        on_success.assert_called_once_with("result")
        on_error.assert_not_called()

    def test_background_task_reports_worker_errors_on_ui_thread(self):
        app = App.__new__(App)
        future = Future()
        app._background_executor = Mock()
        app._background_executor.submit.return_value = future
        app._background_ui_updates = queue.SimpleQueue()
        app.telegram_stop_event = threading.Event()
        app.after = Mock()
        on_success = Mock()
        on_error = Mock()
        failure = RuntimeError("worker failed")

        App._run_background_task(
            app,
            lambda: None,
            on_success,
            on_error,
        )
        future.set_exception(failure)
        App._process_background_ui_updates(app)

        on_success.assert_not_called()
        on_error.assert_called_once_with(failure)

    def test_search_key_events_are_debounced(self):
        app = App.__new__(App)
        app._search_after_id = "previous"
        app.after_cancel = Mock()
        app.after = Mock(return_value="scheduled")
        app._run_order_search = Mock()

        App._search_orders(app, object())

        app.after_cancel.assert_called_once_with("previous")
        app.after.assert_called_once_with(120, app._run_order_search)
        app._run_order_search.assert_not_called()

    def test_selecting_courier_from_orders_table_sends_assignment(self):
        app = App.__new__(App)
        app.order_store = Mock()
        app.order_store.update_order_assignment.return_value = True
        app.database_error = None
        app.load_orders = Mock()
        app._notify_courier_order_assignment = Mock()
        app._order_assignment_in_progress = set()
        app._run_background_task = Mock(
            side_effect=lambda task, on_success, _on_error: on_success(task())
        )

        App._assign_order_courier(
            app,
            {"id": 42, "zone_id": 7},
            "+7 911 111-11-11",
        )

        app.order_store.update_order_assignment.assert_called_once_with(
            42,
            "+7 911 111-11-11",
            7,
        )
        app._notify_courier_order_assignment.assert_called_once_with(42)
        app.load_orders.assert_called_once_with()

    def test_database_indicator_distinguishes_connected_and_disconnected_states(self):
        app = App.__new__(App)
        app.database_status_dot = Mock()
        app.database_status_label = Mock()

        App._set_database_status(app)
        app.database_status_label.configure.assert_called_with(
            text="База данных подключена",
            text_color="#83D19A",
        )

        App._set_database_status(app, sqlite3.OperationalError("database unavailable"))
        app.database_status_label.configure.assert_called_with(
            text="Нет подключения к базе данных",
            text_color="#F28B82",
        )


if __name__ == "__main__":
    unittest.main()
