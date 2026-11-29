import calendar
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import queue
import sqlite3
import sys
import threading
import time
import webbrowser
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from functools import partial
from tkinter import BooleanVar, TclError, messagebox, simpledialog

import customtkinter as ctk
import requests

from Module.address_lookup import resolve_delivery_address
from Module.app_settings import (
    APP_ENV_KEYS,
    load_app_settings,
    normalize_florist_telegram_ids,
    save_app_settings,
)
from Module.data_protection import DataProtectionError
from Module.order_processing import (
    ADDRESS_PREFIX,
    ORDER_COLUMN_HEADERS,
    OrderTableRow,
    filter_orders,
    prepare_orders,
)
from Module.navigation_links import build_navigation_links
from Module.order_storage import OrderStore
from Module.telegram_bot import (
    TelegramAPIError,
    TelegramBot,
    TelegramConflictError,
)
from Module.zone_map import ZoneMapServer

# ==============================
# ЦВЕТА ПРИЛОЖЕНИЯ
# ==============================

BACKGROUND_COLOR = "#F5F7F4"
SIDEBAR_COLOR = "#244D3B"
SURFACE_COLOR = "#FFFFFF"
PRIMARY_COLOR = "#3D654D"
PRIMARY_HOVER_COLOR = "#355A43"
TEXT_COLOR = "#24352B"
MUTED_COLOR = "#78857C"
BORDER_COLOR = "#E6EBE5"
SIDEBAR_MUTED_COLOR = "#AFC7B6"
SIDEBAR_TEXT_COLOR = "#E1E9E3"
STATUS_COLOR = "#D7B978"
SUCCESS_COLOR = "#83D19A"
ERROR_COLOR = "#F28B82"
ORDER_COLUMN_WEIGHTS = (0.9, 1.3, 1.1, 2.3, 1.0, 0.9, 0.9, 1.4, 1.0)
SECRET_SETTINGS = {"DADATA_API", "DADATA_SECRET", "TELEGRAM_BOT_TOKEN"}
SETTING_LABELS = {
    "DADATA_API": "DaData API token",
    "DADATA_SECRET": "DaData secret",
    "TELEGRAM_BOT_TOKEN": "Telegram bot token",
    "FLORIST_TELEGRAM_IDS": "Telegram ID флористов",
}
MONTH_NAMES = (
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
)
WEEKDAY_NAMES = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


class App(ctk.CTk):

    def __init__(self):
        super().__init__()

        # Настройки окна
        ctk.set_appearance_mode("light")

        self.title("ТРАВА — доставка")
        self.geometry("1500x700")
        self.minsize(980, 620)
        self.configure(fg_color=BACKGROUND_COLOR)

        self.order_store = None
        self.database_error = None
        passphrase = simpledialog.askstring(
            "Защита базы данных",
            "Введите мастер-пароль для локальной базы данных.\n"
            "Он не сохраняется и не может быть восстановлен.",
            show="*",
            parent=self,
        )
        if passphrase is None:
            self.destroy()
            return

        # Данные заказов и курьеров хранятся локально в SQLite.
        self.orders = []
        self.couriers = []
        self._orders_table_needs_render = True
        self._order_row_widgets = {}
        self._orders_load_generation = 0
        self._orders_load_future = None
        self._order_search_generation = 0
        self._order_search_future = None
        self._order_details_generation = 0
        self._order_details_future = None
        self._table_render_generation = 0
        self._order_assignment_in_progress = set()
        self._courier_refresh_generation = 0
        self._courier_refresh_future = None
        self._zone_assignments_generation = 0
        self._zone_assignments_future = None
        self._search_after_id = None
        self.selected_date = date.today()
        self._calendar_popup = None
        self._calendar_month = self.selected_date.replace(day=1)
        self._side_panel = None
        self._side_panel_width = 0
        self._scrollable_frames = []
        self.bind("<Configure>", self._resize_side_panel, add="+")
        self.bind_all("<MouseWheel>", self._scroll_scrollable_frame, add="+")
        self.bind_all("<Button-4>", self._scroll_scrollable_frame, add="+")
        self.bind_all("<Button-5>", self._scroll_scrollable_frame, add="+")
        self.telegram_stop_event = threading.Event()
        self.telegram_bot_stop_event = threading.Event()
        self._telegram_restart_generation = 0
        self._background_ui_updates = queue.SimpleQueue()
        self._background_executor = ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="trava-worker",
        )
        self._database_initialization_generation = 0
        self.telegram_bot = None
        self.telegram_thread = None
        self.active_telegram_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.settings_entries = {}
        self.telegram_username = None
        self.zone_map_server = None
        self.bind_all("<Button-1>", self._close_calendar_on_outside_click, add="+")
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # Словарь для хранения страниц
        self.pages = {}

        # Создаём боковое меню
        self._create_sidebar()

        # Создаём страницы приложения
        self._create_pages()

        # Открываем страницу заказов
        self.show_page("Заказы")

        # Загружаем заказы при запуске
        self._render_couriers_table()
        self.after(50, self._process_background_ui_updates)
        self.after(24 * 60 * 60 * 1000, self._run_retention_cleanup)
        self.database_status_label.configure(
            text="Подготовка базы данных...",
            text_color=SIDEBAR_TEXT_COLOR,
        )
        self.database_status_dot.configure(text_color=STATUS_COLOR)
        self.after(0, lambda: self._initialize_database(passphrase))

    def _run_background_task(self, task, on_success, on_error):
        future = self._background_executor.submit(task)

        def complete(completed_future):
            try:
                result = completed_future.result()
            except Exception as error:
                self._background_ui_updates.put(
                    lambda failure=error: on_error(failure)
                )
            else:
                self._background_ui_updates.put(
                    lambda value=result: on_success(value)
                )

        future.add_done_callback(complete)
        return future

    def _initialize_database(self, passphrase):
        if self.telegram_stop_event.is_set():
            return
        generation = self._database_initialization_generation = (
            self._database_initialization_generation + 1
        )
        self._run_background_task(
            OrderStore.has_encryption_metadata,
            lambda has_metadata: self._confirm_database_passphrase(
                passphrase,
                has_metadata,
                generation,
            ),
            lambda error: self._database_initialization_failed(error, generation),
        )

    def _confirm_database_passphrase(self, passphrase, has_metadata, generation):
        if generation != self._database_initialization_generation:
            return
        if not has_metadata:
            confirmation = simpledialog.askstring(
                "Подтверждение мастер-пароля",
                "Введите мастер-пароль ещё раз. Проверка сложности не выполняется.",
                show="*",
                parent=self,
            )
            if confirmation is None or confirmation != passphrase:
                messagebox.showerror(
                    "База данных не открыта",
                    "Пароли не совпали. Данные не были изменены.",
                    parent=self,
                )
                self._on_close()
                return

        self._run_background_task(
            lambda secret=passphrase: OrderStore(passphrase=secret),
            lambda store: self._database_initialization_succeeded(store, generation),
            lambda error: self._database_initialization_failed(error, generation),
        )

    def _database_initialization_succeeded(self, store, generation):
        if generation != self._database_initialization_generation:
            return
        self.order_store = store
        self.database_error = None
        self._set_database_status()
        self.load_orders()
        self._refresh_zone_assignments()
        self._start_telegram_bot()

    def _database_initialization_failed(self, error, generation):
        if generation != self._database_initialization_generation:
            return
        messagebox.showerror(
            "База данных не открыта",
            str(error),
            parent=self,
        )
        self._on_close()

    # ==============================
    # БОКОВОЕ МЕНЮ
    # ==============================

    def _create_sidebar(self):

        sidebar = ctk.CTkFrame(
            self,
            width=230,
            corner_radius=0,
            fg_color=SIDEBAR_COLOR,
        )

        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)

        # Название приложения
        brand = ctk.CTkFrame(sidebar, fg_color="transparent")
        brand.pack(fill="x", padx=22, pady=(28, 34))

        ctk.CTkLabel(
            brand,
            text="ТРАВА",
            font=ctk.CTkFont(family="Arial", size=27, weight="bold"),
            text_color=SURFACE_COLOR,
        ).pack(anchor="w")

        # Название раздела
        ctk.CTkLabel(
            sidebar,
            text="РАБОЧЕЕ ПРОСТРАНСТВО",
            font=ctk.CTkFont(family="Arial", size=10, weight="bold"),
            text_color=SIDEBAR_MUTED_COLOR,
        ).pack(anchor="w", padx=22, pady=(0, 10))

        # Кнопка заказов
        ctk.CTkButton(
            sidebar,
            text="Заказы",
            anchor="w",
            height=44,
            corner_radius=10,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            font=ctk.CTkFont(family="Arial", size=14),
            command=lambda: self.show_page("Заказы"),
        ).pack(fill="x", padx=14, pady=4)

        # Кнопка курьеров
        ctk.CTkButton(
            sidebar,
            text="Курьеры",
            anchor="w",
            height=44,
            corner_radius=10,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            font=ctk.CTkFont(family="Arial", size=14),
            command=lambda: self.show_page("Курьеры"),
        ).pack(fill="x", padx=14, pady=4)

        # Кнопка зон доставок
        ctk.CTkButton(
            sidebar,
            text="Зоны доставок",
            anchor="w",
            height=44,
            corner_radius=10,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            font=ctk.CTkFont(family="Arial", size=14),
            command=lambda: self.show_page("Зоны доставок"),
        ).pack(fill="x", padx=14, pady=4)

        ctk.CTkButton(
            sidebar,
            text="Настройки",
            anchor="w",
            height=44,
            corner_radius=10,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            font=ctk.CTkFont(family="Arial", size=14),
            command=lambda: self.show_page("Настройки"),
        ).pack(fill="x", padx=14, pady=4)

        # Блок состояния системы
        status_card = ctk.CTkFrame(
            sidebar,
            fg_color="transparent",
            corner_radius=0,
        )

        status_card.pack(side="bottom", fill="x", padx=22, pady=20)

        ctk.CTkFrame(
            status_card,
            height=1,
            fg_color="#456956",
        ).pack(fill="x", pady=(0, 16))

        ctk.CTkLabel(
            status_card,
            text="СОСТОЯНИЕ СИСТЕМЫ",
            font=ctk.CTkFont(family="Arial", size=10, weight="bold"),
            text_color=SIDEBAR_MUTED_COLOR,
        ).pack(anchor="w", pady=(0, 8))

        database_status_row = ctk.CTkFrame(status_card, fg_color="transparent")
        database_status_row.pack(fill="x", pady=4)
        self.database_status_dot = ctk.CTkLabel(
            database_status_row,
            text="●",
            font=ctk.CTkFont(family="Arial", size=9),
            text_color=STATUS_COLOR,
        )
        self.database_status_dot.pack(side="left", padx=(0, 7))
        self.database_status_label = ctk.CTkLabel(
            database_status_row,
            text="Проверка базы данных...",
            font=ctk.CTkFont(family="Arial", size=11),
            text_color=SIDEBAR_TEXT_COLOR,
            anchor="w",
            wraplength=178,
            justify="left",
        )
        self.database_status_label.pack(side="left", fill="x", expand=True)
        self._set_database_status(self.database_error)

        telegram_status_row = ctk.CTkFrame(status_card, fg_color="transparent")
        telegram_status_row.pack(fill="x", pady=4)
        self.telegram_status_dot = ctk.CTkLabel(
            telegram_status_row,
            text="●",
            font=ctk.CTkFont(family="Arial", size=9),
            text_color=STATUS_COLOR,
        )
        self.telegram_status_dot.pack(side="left", padx=(0, 7))
        self.telegram_status_label = ctk.CTkLabel(
            telegram_status_row,
            text="Проверка Telegram-бота...",
            font=ctk.CTkFont(family="Arial", size=11),
            text_color=SIDEBAR_TEXT_COLOR,
            anchor="w",
            wraplength=178,
            justify="left",
        )
        self.telegram_status_label.pack(side="left", fill="x", expand=True)

        ctk.CTkLabel(
            status_card,
            text="Заказы сохраняются локально",
            font=ctk.CTkFont(family="Arial", size=11),
            text_color=SIDEBAR_TEXT_COLOR,
            anchor="w",
            wraplength=178,
            justify="left",
        ).pack(anchor="w", pady=4, padx=(16, 0))

    def _set_database_status(self, error=None):
        if error is None:
            self.database_status_dot.configure(text_color=SUCCESS_COLOR)
            self.database_status_label.configure(
                text="База данных подключена",
                text_color=SUCCESS_COLOR,
            )
            return

        self.database_status_dot.configure(text_color=ERROR_COLOR)
        self.database_status_label.configure(
            text="Нет подключения к базе данных",
            text_color=ERROR_COLOR,
        )


    # ==============================
    # СОЗДАНИЕ СТРАНИЦ
    # ==============================

    def _create_pages(self):

        # Общий контейнер для всех страниц
        self.content_frame = ctk.CTkFrame(
            self, fg_color=BACKGROUND_COLOR, corner_radius=0
        )

        self.content_frame.pack(side="left", fill="both", expand=True, padx=42, pady=36)

        # Сохраняем страницы в словаре
        self.pages["Заказы"] = self._create_orders_page()
        self.pages["Курьеры"] = self._create_couriers_page()
        self.pages["Зоны доставок"] = self._create_zones_page()
        self.pages["Настройки"] = self._create_settings_page()

    # ==============================
    # СТРАНИЦА ЗАКАЗОВ
    # ==============================

    def _create_orders_page(self):

        page = ctk.CTkFrame(
            self.content_frame, fg_color=BACKGROUND_COLOR, corner_radius=0
        )

        page.place(relwidth=1, relheight=1)

        # Заголовок
        ctk.CTkLabel(
            page,
            text="Заказы",
            font=ctk.CTkFont(family="Arial", size=30, weight="bold"),
            text_color=TEXT_COLOR,
        ).pack(anchor="w")

        # Выбор даты
        date_controls = ctk.CTkFrame(page, fg_color="transparent")
        date_controls.pack(fill="x", pady=(16, 0))

        ctk.CTkLabel(
            date_controls,
            text="Дата доставки",
            font=ctk.CTkFont(family="Arial", size=12),
            text_color=MUTED_COLOR,
        ).pack(anchor="w", pady=(0, 6))

        date_actions = ctk.CTkFrame(date_controls, fg_color="transparent")
        date_actions.pack(fill="x")

        self.date_picker_button = ctk.CTkButton(
            date_actions,
            text=self.selected_date.strftime("%d.%m.%Y") + "   ▾",
            width=170,
            height=38,
            corner_radius=10,
            fg_color=SURFACE_COLOR,
            hover_color="#EEF3EE",
            border_width=1,
            border_color=BORDER_COLOR,
            text_color=TEXT_COLOR,
            font=ctk.CTkFont(family="Arial", size=13),
            anchor="w",
            command=self._toggle_calendar,
        )
        self.date_picker_button.pack(side="left")

        self.create_order_button = ctk.CTkButton(
            date_actions,
            text="Создать заказ",
            width=140,
            height=38,
            corner_radius=10,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            font=ctk.CTkFont(family="Arial", size=13),
            command=self._open_order_form,
        )
        self.create_order_button.pack(side="left", padx=(8, 0))

        self.refresh_orders_button = ctk.CTkButton(
            date_actions,
            text="Обновить",
            width=120,
            height=38,
            corner_radius=10,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            font=ctk.CTkFont(family="Arial", size=13),
            command=self.load_orders,
        )
        self.refresh_orders_button.pack(side="left", padx=(8, 0))

        order_counts = ctk.CTkFrame(date_actions, fg_color="transparent")
        order_counts.pack(side="right")
        total_count_card = ctk.CTkFrame(
            order_counts,
            fg_color="#EEF3EE",
            corner_radius=10,
        )
        total_count_card.pack(side="left", padx=(0, 8))
        self.total_orders_count_label = ctk.CTkLabel(
            total_count_card,
            text="Всего: —",
            font=ctk.CTkFont(family="Arial", size=14, weight="bold"),
            text_color=TEXT_COLOR,
        )
        self.total_orders_count_label.pack(padx=16, pady=12)

        delivered_count_card = ctk.CTkFrame(
            order_counts,
            fg_color="#E7F2E9",
            corner_radius=10,
        )
        delivered_count_card.pack(side="left")
        self.delivered_orders_count_label = ctk.CTkLabel(
            delivered_count_card,
            text="Доставлено: —",
            font=ctk.CTkFont(family="Arial", size=14, weight="bold"),
            text_color=PRIMARY_COLOR,
        )
        self.delivered_orders_count_label.pack(padx=16, pady=12)

        search_controls = ctk.CTkFrame(page, fg_color="transparent")
        search_controls.pack(fill="x", pady=(12, 0))
        self.order_search_entry = ctk.CTkEntry(
            search_controls,
            height=38,
            placeholder_text=(
                "Поиск по номеру заказа, получателю, телефону, адресу или курьеру"
            ),
        )
        self.order_search_entry.pack(side="left", fill="x", expand=True)
        self.order_search_entry.bind("<KeyRelease>", self._search_orders)
        ctk.CTkButton(
            search_controls,
            text="Очистить",
            width=100,
            height=38,
            corner_radius=10,
            fg_color="#E8ECE8",
            hover_color="#DCE3DC",
            text_color=TEXT_COLOR,
            font=ctk.CTkFont(family="Arial", size=13),
            command=self._clear_order_search,
        ).pack(side="left", padx=(8, 0))

        # Основной блок таблицы заказов
        table = ctk.CTkFrame(
            page,
            fg_color=SURFACE_COLOR,
            corner_radius=14,
            border_width=1,
            border_color=BORDER_COLOR,
        )
        table.pack(fill="both", expand=True, pady=(16, 0))

        header = ctk.CTkFrame(
            table,
            fg_color="#EEF3EE",
            corner_radius=10,
        )
        header.pack(fill="x", padx=(10, 22), pady=(10, 6))
        for column, weight in enumerate(ORDER_COLUMN_WEIGHTS):
            header.grid_columnconfigure(
                column,
                weight=int(weight * 10),
                uniform="order_columns",
            )

        for column, title in enumerate(ORDER_COLUMN_HEADERS):
            header_label = ctk.CTkLabel(
                header,
                text=title,
                font=ctk.CTkFont(family="Arial", size=12, weight="bold"),
                text_color=TEXT_COLOR,
                anchor="w",
                justify="left",
                wraplength=140,
            )
            header_label.bind(
                "<Configure>",
                lambda _event, label=header_label: self._fit_table_label(label),
            )
            header_label.grid(row=0, column=column, sticky="ew", padx=10, pady=12)

        self.orders_table_body = ctk.CTkFrame(table, fg_color=SURFACE_COLOR)
        self.orders_table_body.pack(fill="both", expand=True, padx=(10, 6), pady=(0, 8))

        self.orders_scrollable_frame = self._create_scrollable_frame(
            self.orders_table_body,
            fg_color=SURFACE_COLOR,
            corner_radius=10,
            scrollbar_button_color=PRIMARY_COLOR,
            scrollbar_button_hover_color=PRIMARY_HOVER_COLOR,
        )
        self.orders_scrollable_frame.place(relwidth=1, relheight=1)
        self.orders_rows_frame = ctk.CTkFrame(
            self.orders_scrollable_frame,
            fg_color="transparent",
        )
        self.orders_rows_frame.pack(fill="x", expand=True)
        self.orders_rows_frame.grid_columnconfigure(0, weight=1)

        self.orders_state_label = ctk.CTkLabel(
            self.orders_table_body,
            text="Загрузка заказов...",
            font=ctk.CTkFont(family="Arial", size=16, weight="bold"),
            text_color=MUTED_COLOR,
            fg_color=SURFACE_COLOR,
            wraplength=620,
            justify="center",
        )
        self.orders_state_label.place(relx=0.5, rely=0.5, anchor="center")

        return page

    # ==============================
    # КАЛЕНДАРЬ ВЫБОРА ДАТЫ
    # ==============================

    def _close_calendar_on_outside_click(self, event):
        popup = self._calendar_popup
        if popup is None or not popup.winfo_exists() or not popup.winfo_ismapped():
            return

        for widget in (popup, self.date_picker_button):
            left = widget.winfo_rootx()
            top = widget.winfo_rooty()
            if (
                left <= event.x_root < left + widget.winfo_width()
                and top <= event.y_root < top + widget.winfo_height()
            ):
                return

        popup.destroy()
        self._calendar_popup = None

    def _toggle_calendar(self):
        if (
            self._calendar_popup is not None
            and self._calendar_popup.winfo_exists()
            and self._calendar_popup.winfo_ismapped()
        ):
            self._calendar_popup.destroy()
            self._calendar_popup = None
            return

        self._calendar_month = self.selected_date.replace(day=1)
        self.update_idletasks()
        x = self.date_picker_button.winfo_rootx()
        y = (
            self.date_picker_button.winfo_rooty()
            + self.date_picker_button.winfo_height()
        )

        self._calendar_popup = ctk.CTkToplevel(self)
        self._calendar_popup.title("Выберите дату")
        self._calendar_popup.geometry(f"286x320+{x}+{y}")
        self._calendar_popup.resizable(False, False)
        self._calendar_popup.transient(self)
        self._render_calendar()

    def _render_calendar(self):
        popup = self._calendar_popup
        if popup is None or not popup.winfo_exists():
            return

        for child in popup.winfo_children():
            child.destroy()

        year = self._calendar_month.year
        month = self._calendar_month.month
        calendar_frame = ctk.CTkFrame(
            popup,
            fg_color=SURFACE_COLOR,
            corner_radius=14,
            border_width=1,
            border_color=BORDER_COLOR,
        )
        calendar_frame.pack(fill="both", expand=True, padx=8, pady=8)
        for column in range(7):
            calendar_frame.grid_columnconfigure(column, weight=1)

        header = ctk.CTkFrame(calendar_frame, fg_color="transparent")
        header.grid(row=0, column=0, columnspan=7, sticky="ew", padx=8, pady=(8, 4))
        header.grid_columnconfigure(1, weight=1)

        ctk.CTkButton(
            header,
            text="‹",
            width=32,
            height=30,
            corner_radius=8,
            fg_color="transparent",
            hover_color="#EEF3EE",
            text_color=TEXT_COLOR,
            command=lambda: self._change_calendar_month(-1),
        ).grid(row=0, column=0)

        ctk.CTkLabel(
            header,
            text=f"{MONTH_NAMES[month - 1]} {year}",
            font=ctk.CTkFont(family="Arial", size=13, weight="bold"),
            text_color=TEXT_COLOR,
        ).grid(row=0, column=1)

        ctk.CTkButton(
            header,
            text="›",
            width=32,
            height=30,
            corner_radius=8,
            fg_color="transparent",
            hover_color="#EEF3EE",
            text_color=TEXT_COLOR,
            command=lambda: self._change_calendar_month(1),
        ).grid(row=0, column=2)

        for column, weekday in enumerate(WEEKDAY_NAMES):
            ctk.CTkLabel(
                calendar_frame,
                text=weekday,
                font=ctk.CTkFont(family="Arial", size=10, weight="bold"),
                text_color=MUTED_COLOR,
                width=32,
                height=24,
            ).grid(row=1, column=column, padx=1)

        for row, week in enumerate(calendar.monthcalendar(year, month), start=2):
            for column, day_number in enumerate(week):
                if day_number == 0:
                    ctk.CTkLabel(
                        calendar_frame,
                        text="",
                        width=32,
                        height=32,
                    ).grid(row=row, column=column, padx=1, pady=1)
                    continue

                selected = date(year, month, day_number) == self.selected_date
                ctk.CTkButton(
                    calendar_frame,
                    text=str(day_number),
                    width=32,
                    height=32,
                    corner_radius=8,
                    fg_color=PRIMARY_COLOR if selected else "transparent",
                    hover_color=PRIMARY_HOVER_COLOR if selected else "#EEF3EE",
                    text_color=SURFACE_COLOR if selected else TEXT_COLOR,
                    font=ctk.CTkFont(family="Arial", size=12),
                    command=lambda day=day_number: self._select_date(
                        date(year, month, day)
                    ),
                ).grid(row=row, column=column, padx=1, pady=1)

    def _change_calendar_month(self, offset):
        year = self._calendar_month.year
        month = self._calendar_month.month + offset
        if month < 1:
            year -= 1
            month = 12
        elif month > 12:
            year += 1
            month = 1

        self._calendar_month = date(year, month, 1)
        self._render_calendar()

    def _select_date(self, selected_day):
        self.selected_date = selected_day
        self.date_picker_button.configure(
            text=selected_day.strftime("%d.%m.%Y") + "   ▾"
        )
        if self._calendar_popup is not None and self._calendar_popup.winfo_exists():
            self._calendar_popup.destroy()
        self._calendar_popup = None
        self.after_idle(self.date_picker_button.focus_set)
        self.load_orders(selected_day)

    def _open_order_form(self):
        form_panel = self._open_side_panel("Создать заказ", 540)

        form = self._create_scrollable_frame(
            form_panel,
            fg_color=BACKGROUND_COLOR,
            corner_radius=10,
        )
        form.pack(fill="both", expand=True)
        form.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            form,
            text=f"Новый заказ на {self.selected_date.strftime('%d.%m.%Y')}",
            font=ctk.CTkFont(family="Arial", size=20, weight="bold"),
            text_color=TEXT_COLOR,
        ).grid(row=0, column=0, sticky="w", pady=(4, 14))

        def add_entry(row, label, placeholder=""):
            ctk.CTkLabel(
                form,
                text=label,
                font=ctk.CTkFont(family="Arial", size=12),
                text_color=TEXT_COLOR,
            ).grid(row=row, column=0, sticky="w", pady=(5, 3))
            entry = ctk.CTkEntry(form, height=36, placeholder_text=placeholder)
            entry.grid(row=row + 1, column=0, sticky="ew", pady=(0, 4))
            return entry

        recipient_entry = add_entry(1, "Получатель", "Имя получателя")
        phone_entry = add_entry(3, "Номер телефона", "+7 ...")
        ctk.CTkLabel(
            form,
            text="Адрес: Кировская область, Киров,",
            font=ctk.CTkFont(family="Arial", size=12),
            text_color=TEXT_COLOR,
        ).grid(row=5, column=0, sticky="w", pady=(5, 3))
        address_entry = ctk.CTkEntry(
            form,
            height=36,
            placeholder_text="Улица, дом, корпус",
        )
        address_entry.grid(row=6, column=0, sticky="ew", pady=(0, 4))
        floor_entry = add_entry(7, "Этаж")
        apartment_entry = add_entry(9, "Квартира")
        intercom_entry = add_entry(11, "Домофон")
        ctk.CTkLabel(
            form,
            text="Промежуток доставки",
            font=ctk.CTkFont(family="Arial", size=12),
            text_color=TEXT_COLOR,
        ).grid(row=13, column=0, sticky="w", pady=(5, 3))
        time_range = ctk.CTkFrame(form, fg_color="transparent")
        time_range.grid(row=14, column=0, sticky="ew", pady=(0, 4))
        time_range.grid_columnconfigure((0, 2), weight=1)
        time_entry, get_delivery_time, _ = self._create_time_picker_control(
            time_range,
            placeholder="С: выбрать время",
            title="Начало доставки",
        )
        time_entry.grid(row=0, column=0, sticky="ew")
        ctk.CTkLabel(
            time_range,
            text="—",
            font=ctk.CTkFont(size=14),
            text_color=MUTED_COLOR,
        ).grid(row=0, column=1, padx=8)
        time_end_entry, get_delivery_time_end, _ = self._create_time_picker_control(
            time_range,
            placeholder="По: выбрать время",
            title="Окончание доставки",
        )
        time_end_entry.grid(row=0, column=2, sticky="ew")

        ctk.CTkLabel(
            form,
            text="Комментарий",
            font=ctk.CTkFont(family="Arial", size=12),
            text_color=TEXT_COLOR,
        ).grid(row=15, column=0, sticky="w", pady=(5, 3))
        comment_entry = ctk.CTkTextbox(form, height=80)
        comment_entry.grid(row=16, column=0, sticky="ew", pady=(0, 8))

        recipient_consent = BooleanVar(master=self, value=False)
        ctk.CTkCheckBox(
            form,
            text=(
                "Получено согласие получателя на обработку данных, передачу "
                "адреса DaData и хранение до 90 дней после завершения заказа"
            ),
            variable=recipient_consent,
            text_color=TEXT_COLOR,
        ).grid(row=17, column=0, sticky="w", pady=(0, 8))

        error_label = ctk.CTkLabel(
            form,
            text="",
            text_color=ERROR_COLOR,
            wraplength=440,
            justify="left",
        )
        error_label.grid(row=18, column=0, sticky="w", pady=(0, 6))

        save_button = None

        def save_failed(error):
            if save_button is not None and save_button.winfo_exists():
                save_button.configure(state="normal")
            if isinstance(error, sqlite3.Error):
                self.database_error = error
                self._set_database_status(error)
            if error_label.winfo_exists():
                error_label.configure(text=str(error))

        def save_succeeded(result):
            order_id, zone_id, detection_status, address_lookup_error = result
            if save_button is not None and save_button.winfo_exists():
                save_button.configure(state="normal")
            if self._side_panel is form_panel:
                self._close_side_panel()
            self.load_orders()
            if zone_id is None and self.winfo_exists():
                zone_reason = address_lookup_error or {
                    "outside": "Адрес не попал ни в одну зону.",
                    "ambiguous": "Адрес попал на границу или сразу в несколько зон.",
                    "low_accuracy": "DaData не определила адрес с точностью до дома.",
                }.get(detection_status, "Зону нужно выбрать вручную.")
                messagebox.showwarning(
                    "Зона не определена",
                    f"Заказ сохранён. {zone_reason} Откройте его двойным щелчком "
                    "и выберите зону вручную в подробностях.",
                    parent=self,
                )

        def save_order():
            if self.order_store is None:
                error_label.configure(
                    text=f"База данных недоступна: {self.database_error}"
                )
                return

            try:
                if not recipient_consent.get():
                    raise ValueError(
                        "Перед сохранением получите согласие получателя на "
                        "обработку его данных и передачу адреса DaData."
                    )
                delivery_time = get_delivery_time()
                delivery_time_end = get_delivery_time_end()
                if delivery_time_end and not delivery_time:
                    raise ValueError("Укажите начало промежутка доставки.")
                for value in (delivery_time, delivery_time_end):
                    if value:
                        try:
                            datetime.strptime(value, "%H:%M")
                        except ValueError as error:
                            raise ValueError(
                                "Время укажите в формате ЧЧ:ММ."
                            ) from error
                if delivery_time and delivery_time_end:
                    start_time = datetime.strptime(delivery_time, "%H:%M")
                    end_time = datetime.strptime(delivery_time_end, "%H:%M")
                    if end_time < start_time:
                        raise ValueError(
                            "Время окончания не может быть раньше начала."
                        )

                street_address = address_entry.get()
                if (
                    not recipient_entry.get().strip()
                    or not phone_entry.get().strip()
                    or not street_address.strip()
                ):
                    raise ValueError(
                        "Заполните имя получателя, телефон и адрес."
                    )
                recipient = recipient_entry.get()
                phone = phone_entry.get()
                floor = floor_entry.get()
                apartment = apartment_entry.get()
                intercom = intercom_entry.get()
                order_date = self.selected_date
                comment = comment_entry.get("1.0", "end").strip()
                store = self.order_store
            except ValueError as error:
                error_label.configure(text=str(error))
                return

            def persist_order():
                zone_id = None
                latitude = None
                longitude = None
                detection_status = "unavailable"
                address_lookup_error = None
                try:
                    address_lookup = resolve_delivery_address(
                        street_address,
                        store.detect_delivery_zone,
                    )
                except RuntimeError as error:
                    address_lookup_error = str(error)
                else:
                    zone_id = address_lookup.zone_id
                    latitude = address_lookup.latitude
                    longitude = address_lookup.longitude
                    detection_status = address_lookup.zone_detection_status

                order_id = store.create_order(
                    recipient=recipient,
                    phone=phone,
                    street_address=street_address,
                    floor=floor,
                    apartment=apartment,
                    intercom=intercom,
                    order_date=order_date,
                    delivery_time=delivery_time,
                    delivery_time_end=delivery_time_end,
                    comment=comment,
                    zone_id=zone_id,
                    zone_source="auto" if zone_id is not None else None,
                    zone_detection_status=detection_status,
                    latitude=latitude,
                    longitude=longitude,
                )
                return order_id, zone_id, detection_status, address_lookup_error

            save_button.configure(state="disabled", text="Сохранение...")
            self._run_background_task(
                persist_order,
                save_succeeded,
                save_failed,
            )

        buttons = ctk.CTkFrame(form, fg_color="transparent")
        buttons.grid(row=19, column=0, sticky="ew", pady=(4, 8))
        ctk.CTkButton(
            buttons,
            text="Отмена",
            width=110,
            height=38,
            fg_color="#E8ECE8",
            hover_color="#DCE3DC",
            text_color=TEXT_COLOR,
            command=self._close_side_panel,
        ).pack(side="right", padx=(8, 0))
        save_button = ctk.CTkButton(
            buttons,
            text="Сохранить заказ",
            height=38,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            command=save_order,
        )
        save_button.pack(side="right")
        self.after_idle(recipient_entry.focus_set)

    # ==============================
    # СТРАНИЦА КУРЬЕРОВ
    # ==============================

    def _create_couriers_page(self):

        page = ctk.CTkFrame(
            self.content_frame, fg_color=BACKGROUND_COLOR, corner_radius=0
        )

        page.place(relwidth=1, relheight=1)

        ctk.CTkLabel(
            page,
            text="Курьеры",
            font=ctk.CTkFont(size=30, weight="bold"),
            text_color=TEXT_COLOR,
        ).pack(anchor="w")

        ctk.CTkLabel(
            page,
            text="Нажмите на имя курьера, чтобы открыть историю доставок и расчёт оплаты.",
            font=ctk.CTkFont(size=12),
            text_color=MUTED_COLOR,
        ).pack(anchor="w", pady=(6, 0))

        form = ctk.CTkFrame(page, fg_color="transparent")
        form.pack(fill="x", pady=(20, 12))

        self.courier_name_entry = ctk.CTkEntry(
            form,
            width=240,
            height=38,
            placeholder_text="Имя курьера",
        )
        self.courier_name_entry.pack(side="left", padx=(0, 8))
        self.courier_phone_entry = ctk.CTkEntry(
            form,
            width=220,
            height=38,
            placeholder_text="Номер телефона",
        )
        self.courier_phone_entry.pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            form,
            text="Добавить курьера",
            height=38,
            corner_radius=10,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            command=self._add_courier,
        ).pack(side="left")

        couriers_header = ctk.CTkFrame(page, fg_color="#EEF3EE", corner_radius=8)
        couriers_header.pack(fill="x", pady=(0, 4))
        courier_column_weights = (2.0, 2.0, 2.2, 1.4, 1.2, 1.5)
        for column, weight in enumerate(courier_column_weights):
            couriers_header.grid_columnconfigure(
                column,
                weight=int(weight * 10),
                uniform="courier_columns",
            )
        for column, title in enumerate(
            (
                "Курьер",
                "Номер телефона",
                "Telegram-аккаунт",
                "Подключение",
                "Действия",
                "Удаление",
            )
        ):
            ctk.CTkLabel(
                couriers_header,
                text=title,
                font=ctk.CTkFont(family="Arial", size=12, weight="bold"),
                text_color=TEXT_COLOR,
                anchor="w",
            ).grid(row=0, column=column, sticky="ew", padx=10, pady=10)

        self.courier_column_weights = courier_column_weights
        self.couriers_frame = self._create_scrollable_frame(
            page,
            fg_color=SURFACE_COLOR,
            corner_radius=14,
            border_width=1,
            border_color=BORDER_COLOR,
        )
        self.couriers_frame.pack(fill="both", expand=True, pady=(8, 0))
        return page

    # ==============================
    # СТРАНИЦА ЗОН ДОСТАВОК
    # ==============================

    def _create_zones_page(self):

        page = ctk.CTkFrame(
            self.content_frame, fg_color=BACKGROUND_COLOR, corner_radius=0
        )

        page.place(relwidth=1, relheight=1)

        ctk.CTkLabel(
            page,
            text="Зоны доставок",
            font=ctk.CTkFont(size=30, weight="bold"),
            text_color=TEXT_COLOR,
        ).pack(anchor="w")

        ctk.CTkLabel(
            page,
            text=(
                "Нарисуйте границы зон на карте. Адрес заказа будет "
                "сопоставляться с ними по координатам DaData."
            ),
            font=ctk.CTkFont(size=14),
            text_color=MUTED_COLOR,
            justify="left",
            wraplength=680,
        ).pack(anchor="w", pady=(14, 12))

        controls = ctk.CTkFrame(page, fg_color="transparent")
        controls.pack(anchor="w", pady=(0, 14))
        ctk.CTkButton(
            controls,
            text="Открыть карту зон",
            width=190,
            height=40,
            corner_radius=10,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            command=self._open_zone_map,
        ).pack(side="left")
        ctk.CTkButton(
            controls,
            text="Обновить список",
            width=150,
            height=40,
            corner_radius=10,
            fg_color="#E8ECE8",
            hover_color="#DCE3DC",
            text_color=TEXT_COLOR,
            command=self._refresh_zone_assignments,
        ).pack(side="left", padx=(8, 0))

        zone_header = ctk.CTkFrame(page, fg_color="#EEF3EE", corner_radius=8)
        zone_header.pack(fill="x", pady=(0, 4))
        for column, weight in enumerate((1.1, 2.4, 2.0)):
            zone_header.grid_columnconfigure(
                column,
                weight=int(weight * 10),
                uniform="zone_assignment_columns",
            )
        for column, title in enumerate(
            ("Зона", "Назначенные курьеры", "Действия")
        ):
            ctk.CTkLabel(
                zone_header,
                text=title,
                font=ctk.CTkFont(size=12, weight="bold"),
                text_color=TEXT_COLOR,
                anchor="w",
            ).grid(row=0, column=column, sticky="ew", padx=10, pady=10)

        self.zone_assignments_frame = self._create_scrollable_frame(
            page,
            fg_color=SURFACE_COLOR,
            corner_radius=14,
            border_width=1,
            border_color=BORDER_COLOR,
        )
        self.zone_assignments_frame.pack(fill="both", expand=True, pady=(4, 0))

        return page

    def _create_settings_page(self):
        page = ctk.CTkFrame(
            self.content_frame,
            fg_color=BACKGROUND_COLOR,
            corner_radius=0,
        )
        page.place(relwidth=1, relheight=1)

        ctk.CTkLabel(
            page,
            text="Настройки",
            font=ctk.CTkFont(size=30, weight="bold"),
            text_color=TEXT_COLOR,
        ).pack(anchor="w")
        ctk.CTkLabel(
            page,
            text=(
                "Управление значениями из Config/.env. Секреты скрыты. "
                "Изменения DaData действуют сразу; при смене Telegram-токена "
                "бот переподключится автоматически."
            ),
            font=ctk.CTkFont(size=14),
            text_color=MUTED_COLOR,
            justify="left",
            wraplength=800,
        ).pack(anchor="w", pady=(12, 16))

        form = ctk.CTkFrame(
            page,
            fg_color=SURFACE_COLOR,
            corner_radius=14,
            border_width=1,
            border_color=BORDER_COLOR,
        )
        form.pack(fill="x", anchor="n")
        self.settings_entries = {}
        values = load_app_settings()
        for row, key in enumerate(APP_ENV_KEYS):
            ctk.CTkLabel(
                form,
                text=SETTING_LABELS[key],
                font=ctk.CTkFont(size=13, weight="bold"),
                text_color=TEXT_COLOR,
                anchor="w",
            ).grid(row=row * 2, column=0, sticky="ew", padx=20, pady=(14, 4))
            entry = ctk.CTkEntry(
                form,
                height=38,
                show="*" if key in SECRET_SETTINGS else "",
                placeholder_text="Пусто",
            )
            entry.grid(
                row=row * 2 + 1,
                column=0,
                sticky="ew",
                padx=20,
                pady=(0, 4),
            )
            if values[key]:
                entry.insert(0, values[key])
            self.settings_entries[key] = entry
        form.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            page,
            text=(
                "Для замены секрета выделите поле и введите новое значение. "
                "Пустое поле очищает параметр. Изменения записываются с "
                "ограниченными правами доступа в файл .env."
            ),
            font=ctk.CTkFont(size=12),
            text_color=MUTED_COLOR,
            justify="left",
            wraplength=800,
        ).pack(anchor="w", pady=(12, 8))

        self.settings_status_label = ctk.CTkLabel(
            page,
            text="",
            font=ctk.CTkFont(size=13),
            text_color=MUTED_COLOR,
            anchor="w",
            justify="left",
            wraplength=800,
        )
        self.settings_status_label.pack(anchor="w", pady=(4, 8))
        self.settings_save_button = ctk.CTkButton(
            page,
            text="Сохранить и применить",
            height=40,
            corner_radius=10,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            command=self._save_settings,
        )
        self.settings_save_button.pack(anchor="w")
        return page

    def _save_settings(self):
        values = {
            key: self.settings_entries[key].get().strip()
            for key in APP_ENV_KEYS
        }
        try:
            values["FLORIST_TELEGRAM_IDS"] = normalize_florist_telegram_ids(
                values["FLORIST_TELEGRAM_IDS"]
            )
        except ValueError as error:
            self.settings_status_label.configure(
                text=f"Не удалось сохранить настройки: {error}",
                text_color=ERROR_COLOR,
            )
            return

        def failed(error):
            self.settings_save_button.configure(state="normal")
            self.settings_status_label.configure(
                text=f"Не удалось сохранить настройки: {error}",
                text_color=ERROR_COLOR,
            )

        def succeeded(_result):
            self.settings_save_button.configure(state="normal")
            previous_token = self.active_telegram_token
            previous_florists = (
                set(self.telegram_bot.florist_telegram_ids)
                if self.telegram_bot is not None
                else set()
            )
            for key, value in values.items():
                os.environ[key] = value

            new_token = values["TELEGRAM_BOT_TOKEN"]
            new_florists = set(values["FLORIST_TELEGRAM_IDS"].split(",")) - {""}
            token_changed = new_token != previous_token
            if self.telegram_bot is not None and new_florists != previous_florists:
                self.telegram_bot.set_florist_telegram_ids(new_florists)
            if token_changed:
                self.active_telegram_token = new_token
                self._restart_telegram_bot()
            elif (
                new_token
                and (
                    self.telegram_bot is None
                    or self.telegram_thread is None
                    or not self.telegram_thread.is_alive()
                )
            ):
                self._restart_telegram_bot()

            self.settings_status_label.configure(
                text="Настройки сохранены и применены.",
                text_color=SUCCESS_COLOR,
            )

        self.settings_save_button.configure(state="disabled")
        self._run_background_task(
            lambda: save_app_settings(values),
            succeeded,
            failed,
        )

    def _refresh_zone_assignments(self):
        if self.order_store is None:
            return
        self._zone_assignments_generation += 1
        generation = self._zone_assignments_generation
        previous_load = self._zone_assignments_future
        if previous_load is not None:
            previous_load.cancel()
        store = self.order_store

        def load():
            return (
                store.list_couriers(include_archived=True),
                store.list_delivery_zones_with_couriers(),
            )

        self._zone_assignments_future = self._run_background_task(
            load,
            lambda result: self._apply_zone_assignments(result, generation),
            lambda error: self._show_zone_assignment_error(error, generation),
        )

    def _apply_zone_assignments(self, result, generation=None):
        if (
            generation is not None
            and generation != self._zone_assignments_generation
        ):
            return
        self.couriers, zones = result
        self._render_zone_assignments(zones)

    def _show_zone_assignment_error(self, error, generation=None):
        if (
            generation is not None
            and generation != self._zone_assignments_generation
        ):
            return
        if isinstance(error, sqlite3.Error):
            self.database_error = error
            self._set_database_status(error)
        messagebox.showerror(
            "Не удалось загрузить распределение зон",
            str(error),
            parent=self,
        )

    def _render_zone_assignments(self, zones):
        for child in self.zone_assignments_frame.winfo_children():
            child.destroy()

        if not zones:
            ctk.CTkLabel(
                self.zone_assignments_frame,
                text="Зон пока нет. Создайте их на карте зон.",
                font=ctk.CTkFont(size=14),
                text_color=MUTED_COLOR,
            ).pack(anchor="w", padx=14, pady=16)
            return

        for index, zone in enumerate(zones):
            row = ctk.CTkFrame(
                self.zone_assignments_frame,
                fg_color="#FAFCFA" if index % 2 == 0 else SURFACE_COLOR,
                corner_radius=8,
            )
            row.pack(fill="x", padx=4, pady=3)
            for column, weight in enumerate((1.1, 2.4, 2.0)):
                row.grid_columnconfigure(
                    column,
                    weight=int(weight * 10),
                    uniform="zone_assignment_columns",
                )

            assigned_couriers = zone["couriers"]
            names = ", ".join(str(courier["name"]) for courier in assigned_couriers)
            for column, text in enumerate(
                (
                    str(zone["name"]),
                    names or "Не назначены",
                )
            ):
                ctk.CTkLabel(
                    row,
                    text=text,
                    font=ctk.CTkFont(size=13),
                    text_color=TEXT_COLOR,
                    anchor="w",
                    justify="left",
                    wraplength=480,
                ).grid(row=0, column=column, sticky="ew", padx=10, pady=10)

            actions = ctk.CTkFrame(row, fg_color="transparent")
            actions.grid(row=0, column=2, sticky="ew", padx=8, pady=6)
            for column in range(2):
                actions.grid_columnconfigure(
                    column,
                    weight=1,
                    uniform="zone_actions",
                )
            zone_id = int(zone["id"])
            zone_name = str(zone["name"])
            ctk.CTkButton(
                actions,
                text="Изменить",
                height=32,
                fg_color="#E8ECE8",
                hover_color="#DCE3DC",
                text_color=TEXT_COLOR,
                command=lambda selected_zone_id=zone_id: self._open_zone_map(
                    selected_zone_id
                ),
            ).grid(row=0, column=0, sticky="ew", padx=(0, 4))
            ctk.CTkButton(
                actions,
                text="Курьеры",
                height=32,
                fg_color=PRIMARY_COLOR,
                hover_color=PRIMARY_HOVER_COLOR,
                text_color=SURFACE_COLOR,
                command=lambda selected_zone_id=zone_id, name=zone_name: (
                    self._open_zone_courier_assignment(selected_zone_id, name)
                ),
            ).grid(row=0, column=1, sticky="ew", padx=(4, 0))

    def _open_zone_courier_assignment(self, zone_id: int, zone_name: str):
        panel = self._open_side_panel(f"Курьеры зоны — {zone_name}", 520)
        ctk.CTkLabel(
            panel,
            text="Выберите курьеров, которые будут обслуживать эту зону.",
            font=ctk.CTkFont(size=12),
            text_color=MUTED_COLOR,
            justify="left",
            wraplength=460,
        ).pack(anchor="w", pady=(0, 8))

        active_couriers = [
            courier for courier in self.couriers if courier.get("is_active", 1)
        ]
        if not active_couriers:
            ctk.CTkLabel(
                panel,
                text="Нет активных курьеров для назначения.",
                font=ctk.CTkFont(size=14),
                text_color=TEXT_COLOR,
            ).pack(anchor="w", pady=12)
            return

        courier_frame = self._create_scrollable_frame(
            panel,
            fg_color=BACKGROUND_COLOR,
            corner_radius=10,
        )
        courier_frame.pack(fill="both", expand=True, pady=(0, 10))
        courier_checks: dict[int, ctk.BooleanVar] = {}
        for courier in active_couriers:
            courier_id = int(courier["id"])
            selected = ctk.BooleanVar(value=zone_id in courier["zone_ids"])
            courier_checks[courier_id] = selected
            ctk.CTkCheckBox(
                courier_frame,
                text=f"{courier['name']} — {courier['phone']}",
                variable=selected,
                text_color=TEXT_COLOR,
            ).pack(anchor="w", padx=8, pady=6)

        def save_assignment():
            courier_ids = [
                courier_id
                for courier_id, variable in courier_checks.items()
                if variable.get()
            ]

            def failed(error):
                if save_button.winfo_exists():
                    save_button.configure(state="normal", text="Сохранить курьеров зоны")
                if isinstance(error, sqlite3.Error):
                    self.database_error = error
                    self._set_database_status(error)
                messagebox.showerror(
                    "Не удалось назначить курьеров",
                    str(error),
                    parent=self,
                )

            def succeeded(_result):
                if save_button.winfo_exists():
                    save_button.configure(state="normal", text="Сохранить курьеров зоны")
                if self._side_panel is panel:
                    self._close_side_panel()
                self._refresh_zone_assignments()
                self.load_orders()

            store = self.order_store
            save_button.configure(state="disabled", text="Сохранение...")
            self._run_background_task(
                lambda: store.set_zone_couriers(zone_id, courier_ids),
                succeeded,
                failed,
            )

        save_button = ctk.CTkButton(
            panel,
            text="Сохранить курьеров зоны",
            height=38,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            command=save_assignment,
        )
        save_button.pack(fill="x")

    def _open_zone_map(self, zone_id: int | None = None):
        if self.order_store is None:
            messagebox.showerror(
                "База данных недоступна",
                f"Не удалось открыть карту зон: {self.database_error}",
                parent=self,
            )
            return
        try:
            if self.zone_map_server is None:
                self.zone_map_server = ZoneMapServer(self.order_store)
        except OSError as error:
            messagebox.showerror(
                "Не удалось открыть карту зон",
                str(error),
                parent=self,
            )
            return
        map_url = (
            self.zone_map_server.url_for_zone(zone_id)
            if zone_id is not None
            else self.zone_map_server.url
        )

        def browser_failed(error):
            messagebox.showerror(
                "Не удалось открыть карту зон",
                f"Не удалось открыть браузер: {error}\nОткройте ссылку вручную:\n"
                f"{map_url}",
                parent=self,
            )

        def browser_opened(opened):
            if not opened:
                browser_failed("система не подтвердила запуск браузера")

        self._run_background_task(
            lambda: webbrowser.open(map_url),
            browser_opened,
            browser_failed,
        )

    # ==============================
    # ПЕРЕКЛЮЧЕНИЕ СТРАНИЦ
    # ==============================

    def show_page(self, page_name):
        if self._side_panel is not None:
            self._close_side_panel()
        self.pages[page_name].tkraise()
        if page_name == "Зоны доставок":
            self._refresh_zone_assignments()

    # ==============================
    # ЗАГРУЗКА ЗАКАЗОВ
    # ==============================

    def _create_scrollable_frame(self, *args, **kwargs):
        frame = ctk.CTkScrollableFrame(*args, **kwargs)
        self._scrollable_frames.append(frame)
        frame.bind(
            "<Destroy>",
            lambda event, scrollable=frame: self._discard_scrollable_frame(
                event,
                scrollable,
            ),
            add="+",
        )
        return frame

    def _discard_scrollable_frame(self, event, frame):
        if event.widget is frame and frame in self._scrollable_frames:
            self._scrollable_frames.remove(frame)

    def _scrollable_frame_at_event(self, event):
        for frame in reversed(self._scrollable_frames):
            if frame._check_if_valid_scroll(event.widget):
                return frame
        return None

    def _scroll_scrollable_frame(self, event):
        frame = self._scrollable_frame_at_event(event)
        if frame is None:
            return

        if sys.platform == "darwin":
            steps = -getattr(event, "delta", 0)
        elif sys.platform.startswith("win"):
            steps = -int(getattr(event, "delta", 0) / 6)
        else:
            button = getattr(event, "num", 0)
            if button not in (4, 5):
                return
            steps = -1 if button == 4 else 1

        if not steps:
            return

        canvas = frame._parent_canvas
        if canvas.yview() != (0.0, 1.0):
            canvas.yview_scroll(steps, "units")
        return "break"

    def load_orders(self, selected_day=None):
        if selected_day is None:
            selected_day = self.selected_date

        self._orders_load_generation += 1
        generation = self._orders_load_generation
        if not self.orders or self._orders_table_needs_render:
            self._show_orders_state("Загрузка заказов...")
        if self.order_store is None:
            self._update_order_counts(None, None)
            error = self.database_error or RuntimeError("База данных недоступна.")
            self._set_database_status(error)
            self._show_orders_state(
                f"Не удалось загрузить заказы из базы данных:\n{error}",
                text_color=ERROR_COLOR,
            )
            return

        previous_load = getattr(self, "_orders_load_future", None)
        if previous_load is not None:
            previous_load.cancel()
        self._orders_load_future = self._background_executor.submit(
            self._load_orders_in_background,
            selected_day,
            generation,
        )

    def _load_orders_in_background(self, selected_day, generation):
        try:
            orders = self.order_store.list_orders(selected_day)
            order_counts = self.order_store.get_order_counts(selected_day)
            couriers = self.order_store.list_couriers(include_archived=True)
        except (DataProtectionError, OSError, sqlite3.Error, ValueError) as error:
            self._background_ui_updates.put(
                lambda token=generation, load_error=error: (
                    self._show_order_load_error(token, load_error)
                )
            )
            return

        self._background_ui_updates.put(
            lambda token=generation, loaded_orders=orders, counts=order_counts, loaded_couriers=couriers: (
                self._apply_loaded_orders(
                    token,
                    loaded_orders,
                    counts,
                    loaded_couriers,
                )
            )
        )

    def _show_order_load_error(self, generation, error):
        if generation != self._orders_load_generation:
            return

        self.database_error = error
        self._update_order_counts(None, None)
        self._set_database_status(error)
        self._show_orders_state(
            f"Не удалось загрузить заказы из базы данных:\n{error}",
            text_color=ERROR_COLOR,
        )

    def _apply_loaded_orders(self, generation, orders, order_counts, couriers):
        if generation != self._orders_load_generation:
            return

        should_render = (
            orders != self.orders
            or couriers != self.couriers
            or self._orders_table_needs_render
        )
        self.orders = orders
        self.couriers = couriers
        self.database_error = None
        self._update_order_counts(
            order_counts["total"],
            order_counts["delivered"],
        )
        self._set_database_status()
        if should_render:
            self._search_orders()
            self._render_couriers_table()

    # ==============================
    # ОБРАБОТКА ПОЛУЧЕННЫХ ЗАКАЗОВ
    # ==============================

    def _update_order_counts(self, total, delivered):
        total_text = "—" if total is None else str(total)
        delivered_text = "—" if delivered is None else str(delivered)
        self.total_orders_count_label.configure(text=f"Всего: {total_text}")
        self.delivered_orders_count_label.configure(
            text=f"Доставлено: {delivered_text}"
        )

    def _search_orders(self, _event=None):
        if _event is not None:
            if self._search_after_id is not None:
                self.after_cancel(self._search_after_id)
            self._search_after_id = self.after(
                120,
                self._run_order_search,
            )
            return
        if self._search_after_id is not None:
            self.after_cancel(self._search_after_id)
            self._search_after_id = None
        self._run_order_search()

    def _run_order_search(self):
        self._search_after_id = None
        self._order_search_generation += 1
        generation = self._order_search_generation
        previous_search = getattr(self, "_order_search_future", None)
        if previous_search is not None:
            previous_search.cancel()
        query = self.order_search_entry.get()
        orders = tuple(self.orders)

        def apply_results(rows):
            if generation == self._order_search_generation:
                self._render_orders_table(rows)

        def search_failed(error):
            if generation != self._order_search_generation:
                return
            logging.error("Could not search orders: %s", error)
            self._show_orders_state(
                f"Не удалось выполнить поиск заказов: {error}",
                text_color=ERROR_COLOR,
            )

        self._order_search_future = self._run_background_task(
            lambda: prepare_orders(filter_orders(orders, query)),
            apply_results,
            search_failed,
        )

    def _clear_order_search(self):
        self.order_search_entry.delete(0, "end")
        self._search_orders()

    def _clear_order_rows(self):
        for row_widgets in self._order_row_widgets.values():
            row_widgets["frame"].pack_forget()

    def _fit_table_label(self, label):
        wraplength = max(label.winfo_width() - 16, 32)
        if label.cget("wraplength") != wraplength:
            label.configure(wraplength=wraplength)

    def _create_time_picker_control(
        self,
        parent,
        *,
        initial_value="",
        placeholder="Выбрать время",
        title="Время доставки",
    ):
        value = {"time": initial_value}
        button = ctk.CTkButton(
            parent,
            text=initial_value or placeholder,
            height=36,
            fg_color=SURFACE_COLOR,
            hover_color="#EEF3EE",
            text_color=TEXT_COLOR,
            border_width=1,
            border_color=BORDER_COLOR,
        )

        def set_value(new_value):
            value["time"] = new_value
            button.configure(text=new_value or placeholder)

        button.configure(
            command=lambda: self._open_time_picker(
                value["time"],
                set_value,
                title=title,
            )
        )
        return button, lambda: value["time"], set_value

    def _open_time_picker(self, initial_value, on_selected, *, title):
        try:
            initial_time = datetime.strptime(initial_value, "%H:%M")
            hour, minute = initial_time.hour, initial_time.minute
        except (TypeError, ValueError):
            hour, minute = 9, 0

        window = ctk.CTkToplevel(self)
        window.title(title)
        window.geometry("360x390")
        window.resizable(False, False)
        window.transient(self)

        ctk.CTkLabel(
            window,
            text=title,
            font=ctk.CTkFont(size=18, weight="bold"),
            text_color=TEXT_COLOR,
        ).pack(pady=(18, 8))

        wheels = ctk.CTkFrame(window, fg_color="transparent")
        wheels.pack(fill="x", padx=24, pady=4)
        wheels.grid_columnconfigure((0, 1), weight=1)

        def create_wheel_column(column, label, initial, limit):
            wheel = ctk.CTkFrame(
                wheels,
                fg_color=SURFACE_COLOR,
                corner_radius=12,
                border_width=1,
                border_color=BORDER_COLOR,
            )
            wheel.grid(row=0, column=column, sticky="nsew", padx=6)
            ctk.CTkLabel(
                wheel,
                text=label,
                font=ctk.CTkFont(size=12),
                text_color=MUTED_COLOR,
            ).pack(pady=(10, 4))

            number = {"value": initial}
            previous = ctk.CTkLabel(
                wheel,
                text="",
                font=ctk.CTkFont(size=15),
                text_color=MUTED_COLOR,
            )
            selected = ctk.CTkLabel(
                wheel,
                text="",
                width=78,
                height=44,
                corner_radius=8,
                fg_color="#EEF3EE",
                font=ctk.CTkFont(size=26, weight="bold"),
                text_color=TEXT_COLOR,
            )
            following = ctk.CTkLabel(
                wheel,
                text="",
                font=ctk.CTkFont(size=15),
                text_color=MUTED_COLOR,
            )

            def refresh():
                previous.configure(text=f"{(number['value'] - 1) % limit:02d}")
                selected.configure(text=f"{number['value']:02d}")
                following.configure(text=f"{(number['value'] + 1) % limit:02d}")

            def change(amount):
                number["value"] = (number["value"] + amount) % limit
                refresh()

            def scroll(event):
                delta = getattr(event, "delta", 0)
                if delta:
                    steps = max(1, round(abs(delta) / 120))
                    change(-steps if delta > 0 else steps)
                elif getattr(event, "num", 0) in (4, 5):
                    change(-1 if event.num == 4 else 1)
                else:
                    return
                return "break"

            up_button = ctk.CTkButton(
                wheel,
                text="▲",
                width=42,
                height=28,
                fg_color="transparent",
                hover_color="#EEF3EE",
                text_color=MUTED_COLOR,
                command=lambda: change(-1),
            )
            up_button.pack(pady=(0, 1))
            previous.pack(pady=1)
            selected.pack(pady=2)
            following.pack(pady=1)
            down_button = ctk.CTkButton(
                wheel,
                text="▼",
                width=42,
                height=28,
                fg_color="transparent",
                hover_color="#EEF3EE",
                text_color=MUTED_COLOR,
                command=lambda: change(1),
            )
            down_button.pack(pady=(1, 8))
            for widget in (wheel, previous, selected, following, up_button, down_button):
                widget.bind("<MouseWheel>", scroll, add="+")
                widget.bind("<Button-4>", scroll, add="+")
                widget.bind("<Button-5>", scroll, add="+")

            refresh()
            return number

        hour_value = create_wheel_column(0, "Часы", hour, 24)
        minute_value = create_wheel_column(1, "Минуты", minute, 60)

        ctk.CTkLabel(
            window,
            text="Прокручивайте колесо или используйте стрелки",
            font=ctk.CTkFont(size=11),
            text_color=MUTED_COLOR,
        ).pack(pady=(8, 12))

        buttons = ctk.CTkFrame(window, fg_color="transparent")
        buttons.pack(fill="x", padx=24, pady=(0, 16))

        def clear_time():
            on_selected("")
            window.destroy()

        def confirm_time():
            on_selected(f"{hour_value['value']:02d}:{minute_value['value']:02d}")
            window.destroy()

        ctk.CTkButton(
            buttons,
            text="Без времени",
            width=105,
            fg_color="#E8ECE8",
            hover_color="#DCE3DC",
            text_color=TEXT_COLOR,
            command=clear_time,
        ).pack(side="left")
        ctk.CTkButton(
            buttons,
            text="Отмена",
            width=80,
            fg_color="transparent",
            hover_color="#EEF3EE",
            text_color=TEXT_COLOR,
            command=window.destroy,
        ).pack(side="right", padx=(8, 0))
        ctk.CTkButton(
            buttons,
            text="Готово",
            width=90,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            command=confirm_time,
        ).pack(side="right")
        window.grab_set()

    def _open_side_panel(self, title: str, width: int):
        if self._side_panel is not None and self._side_panel.winfo_exists():
            self._side_panel.destroy()

        panel_width = min(width, max(self.winfo_width() - 270, 320))
        panel_height = max(self.winfo_height() - 48, 320)
        panel = ctk.CTkFrame(
            self,
            width=panel_width,
            height=panel_height,
            fg_color=SURFACE_COLOR,
            corner_radius=14,
            border_width=1,
            border_color=BORDER_COLOR,
        )
        self._side_panel = panel
        self._side_panel_width = width
        panel.place(
            relx=1,
            x=-24,
            y=24,
            anchor="ne",
            relwidth=panel_width / max(self.winfo_width(), 1),
            relheight=0.93,
        )
        panel.lift()

        header = ctk.CTkFrame(panel, fg_color="transparent")
        header.pack(fill="x", padx=18, pady=(14, 8))
        ctk.CTkLabel(
            header,
            text=title,
            font=ctk.CTkFont(size=20, weight="bold"),
            text_color=TEXT_COLOR,
            anchor="w",
        ).pack(side="left", fill="x", expand=True)
        ctk.CTkButton(
            header,
            text="×",
            width=34,
            height=34,
            fg_color="transparent",
            hover_color="#EEF3EE",
            text_color=TEXT_COLOR,
            font=ctk.CTkFont(size=20),
            command=self._close_side_panel,
        ).pack(side="right")

        content = ctk.CTkFrame(panel, fg_color="transparent")
        content.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        return content

    def _close_side_panel(self):
        if self._side_panel is not None and self._side_panel.winfo_exists():
            panel = self._side_panel
            self._side_panel = None

            def prepare_partially_created_checkboxes(widget):
                try:
                    children = widget.winfo_children()
                except TclError:
                    return
                for child in children:
                    if isinstance(child, ctk.CTkCheckBox):
                        if not hasattr(child, "_variable"):
                            child._variable = None
                        if not hasattr(child, "_font"):
                            child._font = None
                        if not hasattr(child, "_text_label"):
                            child._text_label = None
                    prepare_partially_created_checkboxes(child)

            prepare_partially_created_checkboxes(panel)
            panel.destroy()
        else:
            self._side_panel = None
        self._side_panel = None

    def _resize_side_panel(self, event):
        if (
            event.widget is self
            and self._side_panel is not None
            and self._side_panel.winfo_exists()
        ):
            panel_width = min(
                self._side_panel_width,
                max(event.width - 270, 320),
            )
            self._side_panel.place_configure(
                relwidth=panel_width / max(event.width, 1),
            )

    def _show_orders_state(self, message, text_color=MUTED_COLOR):
        self._table_render_generation += 1
        self._clear_order_rows()
        self.orders_scrollable_frame.place_forget()
        self.orders_state_label.configure(text=message, text_color=text_color)
        self.orders_state_label.place(relx=0.5, rely=0.5, anchor="center")
        self._orders_table_needs_render = True

    def _render_orders_table(self, rows: list[OrderTableRow]):
        self._table_render_generation += 1
        generation = self._table_render_generation
        more_button = getattr(self, "_orders_more_button", None)
        if more_button is not None and more_button.winfo_exists():
            more_button.destroy()
        self._orders_more_button = None
        if not rows:
            if self.order_search_entry.get().strip() and self.orders:
                message = "По запросу ничего не найдено."
            else:
                message = "На выбранную дату заказов нет."
            self._show_orders_state(message)
            return

        orders_by_id = {str(item.get("id")): item for item in self.orders}
        active_order_ids = set(orders_by_id)
        for order_id in tuple(self._order_row_widgets):
            if order_id not in active_order_ids:
                self._order_row_widgets.pop(order_id)["frame"].destroy()
        self._clear_order_rows()

        self.orders_state_label.place_forget()
        self.orders_scrollable_frame.place(relwidth=1, relheight=1)
        render_limit = {"count": min(100, len(rows))}

        def render_batch(start_index):
            if generation != self._table_render_generation:
                return

            end_index = min(start_index + 4, render_limit["count"])
            for row_index in range(start_index, end_index):
                order = rows[row_index]
                order_id = order.order_id or f"row:{row_index}"
                order_data = orders_by_id.get(str(order.order_id))
                row_widgets = self._order_row_widgets.get(order_id)
                if row_widgets is None:
                    row_widgets = self._create_order_row(order, order_data)
                    self._order_row_widgets[order_id] = row_widgets

                row_frame = row_widgets["frame"]
                row_frame.configure(
                    fg_color="#FAFCFA" if row_index % 2 == 0 else SURFACE_COLOR
                )
                for column, value in enumerate(order.values):
                    cell = row_widgets["cells"].get(column)
                    if cell is not None:
                        cell.configure(text=value)

                courier_menu = row_widgets["courier_menu"]
                if courier_menu is not None and order_data is not None:
                    _, phone_by_label = self._courier_choices_for_order(order_data)
                    current_phone = order_data.get("courier_phone")
                    current_label = next(
                        (
                            label
                            for label, phone in phone_by_label.items()
                            if phone == current_phone
                        ),
                        "— Не назначен —",
                    )
                    row_widgets["courier_variable"].set(current_label)
                    courier_menu.configure(
                        values=list(phone_by_label),
                        command=lambda label, item=order_data, mapping=phone_by_label: (
                            self._assign_order_courier(item, mapping[label])
                        ),
                    )

                row_frame.pack(fill="x", padx=2, pady=2)

            if end_index < len(rows):
                if end_index < render_limit["count"]:
                    self.after(
                        1,
                        lambda next_index=end_index: render_batch(next_index),
                    )
                else:
                    self._orders_table_needs_render = False
                    remaining = len(rows) - render_limit["count"]

                    def show_more():
                        self._orders_more_button.destroy()
                        self._orders_more_button = None
                        next_index = render_limit["count"]
                        render_limit["count"] = min(
                            next_index + 100,
                            len(rows),
                        )
                        render_batch(next_index)

                    self._orders_more_button = ctk.CTkButton(
                        self.orders_rows_frame,
                        text=f"Показать ещё ({remaining})",
                        height=36,
                        fg_color="#E8ECE8",
                        hover_color="#DCE3DC",
                        text_color=TEXT_COLOR,
                        command=show_more,
                    )
                    self._orders_more_button.pack(fill="x", padx=8, pady=8)
            else:
                self._orders_table_needs_render = False

        render_batch(0)

    def _create_order_row(self, order: OrderTableRow, order_data):
        row_frame = ctk.CTkFrame(
            self.orders_rows_frame,
            fg_color=SURFACE_COLOR,
            corner_radius=8,
        )
        open_details = lambda _event, order_id=order.order_id: (
            self._open_order_details(order_id)
        )
        row_frame.bind("<Double-Button-1>", open_details)

        for column, weight in enumerate(ORDER_COLUMN_WEIGHTS):
            row_frame.grid_columnconfigure(
                column,
                weight=int(weight * 10),
                uniform="order_columns",
            )

        cells = {}
        courier_menu = None
        courier_variable = None
        if order_data is not None:
            _, phone_by_label = self._courier_choices_for_order(order_data)
            current_phone = order_data.get("courier_phone")
            current_label = next(
                (
                    label
                    for label, phone in phone_by_label.items()
                    if phone == current_phone
                ),
                "— Не назначен —",
            )
            courier_variable = ctk.StringVar(value=current_label)

        for column, value in enumerate(order.values):
            if column == len(ORDER_COLUMN_HEADERS) - 1 and order_data is not None:
                courier_menu = ctk.CTkOptionMenu(
                    row_frame,
                    values=list(phone_by_label),
                    variable=courier_variable,
                    width=140,
                    height=32,
                    fg_color=PRIMARY_COLOR,
                    button_color=PRIMARY_HOVER_COLOR,
                    button_hover_color=PRIMARY_HOVER_COLOR,
                    dropdown_fg_color=SURFACE_COLOR,
                    dropdown_text_color=TEXT_COLOR,
                    command=lambda label, item=order_data, mapping=phone_by_label: (
                        self._assign_order_courier(item, mapping[label])
                    ),
                )
                courier_menu.grid(
                    row=0,
                    column=column,
                    sticky="ew",
                    padx=6,
                    pady=6,
                )
                continue

            cell = ctk.CTkLabel(
                row_frame,
                text=value,
                font=ctk.CTkFont(family="Arial", size=12),
                text_color=TEXT_COLOR,
                anchor="w",
                justify="left",
                wraplength=250 if column in (3, 7) else 150,
            )
            cell.bind(
                "<Configure>",
                lambda _event, label=cell: self._fit_table_label(label),
            )
            cell.bind("<Double-Button-1>", open_details)
            cell.grid(
                row=0,
                column=column,
                sticky="nsew",
                padx=10,
                pady=10,
            )
            cells[column] = cell

        return {
            "frame": row_frame,
            "cells": cells,
            "courier_menu": courier_menu,
            "courier_variable": courier_variable,
        }

    def _courier_choices_for_order(self, order, couriers=None):
        zone_id = order.get("zone_id")
        try:
            zone_id = int(zone_id) if zone_id is not None else None
        except (TypeError, ValueError):
            zone_id = None

        current_phone = order.get("courier_phone")
        couriers = [
            courier
            for courier in (self.couriers if couriers is None else couriers)
            if courier.get("is_active", 1)
            or (
                current_phone is not None
                and str(courier["phone"]) == str(current_phone)
            )
        ]
        couriers = self._couriers_for_zone_first(couriers, zone_id)
        name_counts: dict[str, int] = {}
        for courier in couriers:
            name = str(courier["name"])
            name_counts[name] = name_counts.get(name, 0) + 1

        choices = {}
        for courier in couriers:
            name = str(courier["name"])
            is_zone_courier = (
                zone_id is not None
                and zone_id in courier.get("zone_ids", [])
            )
            label = (
                f"{name} — {courier['phone']}"
                if name_counts[name] > 1
                else name
            )
            if not courier.get("is_active", 1):
                label += " · архив"
            elif is_zone_courier:
                label += " · зона"
            choices[label] = str(courier["phone"])
        choices["— Не назначен —"] = None
        return list(choices), choices

    @staticmethod
    def _couriers_for_zone_first(couriers, zone_id):
        return sorted(
            couriers,
            key=lambda courier: (
                zone_id is None or zone_id not in courier.get("zone_ids", []),
                str(courier["name"]).casefold(),
                int(courier["id"]),
            ),
        )

    def _assign_order_courier(self, order, courier_phone):
        if self.order_store is None:
            messagebox.showerror(
                "База данных недоступна",
                str(self.database_error),
                parent=self,
            )
            return
        order_id = int(order["id"])
        in_progress = getattr(self, "_order_assignment_in_progress", set())
        if order_id in in_progress:
            return
        self._order_assignment_in_progress = in_progress
        in_progress.add(order_id)
        store = self.order_store
        zone_id = int(order["zone_id"]) if order["zone_id"] is not None else None

        def failed(error):
            in_progress.discard(order_id)
            if isinstance(error, sqlite3.Error):
                self.database_error = error
                self._set_database_status(error)
            messagebox.showerror(
                "Не удалось назначить курьера",
                str(error),
                parent=self,
            )
            self.load_orders()

        def succeeded(courier_changed):
            in_progress.discard(order_id)
            self.load_orders()
            if courier_changed and courier_phone is not None:
                self._notify_courier_order_assignment(order_id)

        self._run_background_task(
            lambda: store.update_order_assignment(order_id, courier_phone, zone_id),
            succeeded,
            failed,
        )

    def _open_order_details(self, order_id):
        if order_id is None:
            return
        if self.order_store is None:
            messagebox.showerror(
                "База данных недоступна",
                str(self.database_error),
                parent=self,
            )
            return

        store = self.order_store
        self._order_details_generation += 1
        generation = self._order_details_generation
        if self._order_details_future is not None:
            self._order_details_future.cancel()

        def loaded(result):
            if generation == self._order_details_generation:
                self._render_order_details(order_id, result)

        def failed(error):
            if generation == self._order_details_generation:
                self._show_order_details_error(error)

        self._order_details_future = self._run_background_task(
            lambda: (
                store.get_order(int(order_id)),
                store.list_delivery_zones(),
                store.list_couriers(include_archived=True),
            ),
            loaded,
            failed,
        )

    def _show_order_details_error(self, error):
        if isinstance(error, sqlite3.Error):
            self.database_error = error
            self._set_database_status(error)
        messagebox.showerror("Не удалось открыть заказ", str(error), parent=self)

    def _render_order_details(self, order_id, result):
        order, zones, couriers = result
        if order is None:
            messagebox.showerror(
                "Заказ не найден",
                "Обновите список заказов.",
                parent=self,
            )
            return

        details_panel = self._open_side_panel(f"Заказ {order['order_no']}", 500)

        details = self._create_scrollable_frame(
            details_panel,
            fg_color=BACKGROUND_COLOR,
            corner_radius=10,
        )
        details.pack(fill="both", expand=True)
        details.grid_columnconfigure(0, weight=1)

        def add_detail(row, title, value):
            ctk.CTkLabel(
                details,
                text=title,
                font=ctk.CTkFont(size=11, weight="bold"),
                text_color=MUTED_COLOR,
            ).grid(row=row, column=0, sticky="w", pady=(5, 0))
            ctk.CTkLabel(
                details,
                text=str(value) if value not in (None, "") else "—",
                font=ctk.CTkFont(size=13),
                text_color=TEXT_COLOR,
                justify="left",
                wraplength=440,
            ).grid(row=row + 1, column=0, sticky="ew", pady=(0, 3))

        def add_editable_entry(row, title, value, placeholder=""):
            ctk.CTkLabel(
                details,
                text=title,
                font=ctk.CTkFont(size=11, weight="bold"),
                text_color=MUTED_COLOR,
            ).grid(row=row, column=0, sticky="w", pady=(5, 0))
            entry = ctk.CTkEntry(
                details,
                height=36,
                placeholder_text=placeholder,
            )
            entry.insert(0, str(value or ""))
            entry.grid(row=row + 1, column=0, sticky="ew", pady=(0, 3))
            return entry

        recipient_entry = add_editable_entry(
            1, "Получатель", order["recipient"], "Имя получателя"
        )
        phone_entry = add_editable_entry(
            3, "Телефон получателя", order["phone"], "+7 ..."
        )
        address_entry = add_editable_entry(
            5,
            f"Адрес ({ADDRESS_PREFIX})",
            order["street_address"],
            "Улица, дом, корпус",
        )
        floor_entry = add_editable_entry(7, "Этаж", order["floor"])
        apartment_entry = add_editable_entry(9, "Квартира", order["apartment"])
        intercom_entry = add_editable_entry(11, "Домофон", order["intercom"])
        try:
            order_date_value = date.fromisoformat(str(order["order_date"])).strftime(
                "%d.%m.%Y"
            )
        except ValueError:
            order_date_value = str(order["order_date"])
        order_date_entry = add_editable_entry(
            13, "Дата доставки", order_date_value, "ДД.ММ.ГГГГ"
        )

        ctk.CTkLabel(
            details,
            text="Промежуток доставки",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=MUTED_COLOR,
        ).grid(row=15, column=0, sticky="w", pady=(5, 3))
        time_range = ctk.CTkFrame(details, fg_color="transparent")
        time_range.grid(row=16, column=0, sticky="ew", pady=(0, 4))
        time_range.grid_columnconfigure((0, 2), weight=1)
        time_entry, get_delivery_time, _ = self._create_time_picker_control(
            time_range,
            initial_value=str(order["delivery_time"] or ""),
            placeholder="С: выбрать",
            title="Начало доставки",
        )
        time_entry.grid(row=0, column=0, sticky="ew")
        ctk.CTkLabel(
            time_range,
            text="—",
            font=ctk.CTkFont(size=14),
            text_color=MUTED_COLOR,
        ).grid(row=0, column=1, padx=8)
        time_end_entry, get_delivery_time_end, _ = self._create_time_picker_control(
            time_range,
            initial_value=str(order["delivery_time_end"] or ""),
            placeholder="По: выбрать",
            title="Окончание доставки",
        )
        time_end_entry.grid(row=0, column=2, sticky="ew")

        ctk.CTkLabel(
            details,
            text="Комментарий",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=MUTED_COLOR,
        ).grid(row=17, column=0, sticky="w", pady=(5, 0))
        comment_entry = ctk.CTkTextbox(details, height=72)
        comment_entry.insert("1.0", str(order["comment"] or ""))
        comment_entry.grid(row=18, column=0, sticky="ew", pady=(0, 3))
        add_detail(19, "Текущий статус", order["status"])

        detection_labels = {
            "matched": "Зона определена автоматически по DaData",
            "outside": "Адрес не попал ни в одну зону — выберите вручную",
            "ambiguous": "Адрес относится к нескольким зонам — выберите вручную",
            "low_accuracy": "DaData не определила адрес до дома — выберите вручную",
            "unavailable": "Зона не определена — выберите вручную",
            "manual": "Зона выбрана вручную",
            "unassigned": "Зона не выбрана",
        }
        add_detail(
            21,
            "Определение зоны",
            detection_labels.get(
                order["zone_detection_status"],
                "Зона не определена — выберите вручную",
            ),
        )

        zone_options = {"— Не определена —": None}
        zone_names = {}
        for zone in zones:
            zone_options[str(zone["name"])] = int(zone["id"])
            zone_names[int(zone["id"])] = str(zone["name"])
        navigation_links = build_navigation_links(order)
        if navigation_links:
            ctk.CTkLabel(
                details,
                text="Открыть маршрут",
                font=ctk.CTkFont(size=11, weight="bold"),
                text_color=MUTED_COLOR,
            ).grid(row=27, column=0, sticky="w", pady=(5, 3))
            navigation_buttons = ctk.CTkFrame(details, fg_color="transparent")
            navigation_buttons.grid(row=28, column=0, sticky="ew", pady=(0, 8))
            navigation_buttons.grid_columnconfigure((0, 1, 2), weight=1)
            for column, (label, url) in enumerate(navigation_links.items()):
                ctk.CTkButton(
                    navigation_buttons,
                    text=label,
                    height=34,
                    fg_color=PRIMARY_COLOR,
                    hover_color=PRIMARY_HOVER_COLOR,
                    text_color=SURFACE_COLOR,
                    command=partial(self._open_navigation_link, url),
                ).grid(row=0, column=column, sticky="ew", padx=(0, 5))

        current_zone_id = order["zone_id"]
        if current_zone_id is not None and int(current_zone_id) not in zone_names:
            inactive_name = str(order.get("zone_name") or "Старая зона")
            inactive_label = f"{inactive_name} (неактивна)"
            zone_options[inactive_label] = int(current_zone_id)
            zone_names[int(current_zone_id)] = inactive_label
        current_zone_label = (
            zone_names.get(int(current_zone_id), "— Не определена —")
            if current_zone_id is not None
            else "— Не определена —"
        )
        ctk.CTkLabel(
            details,
            text="Зона доставки",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=MUTED_COLOR,
        ).grid(row=23, column=0, sticky="w", pady=(8, 3))
        zone_menu = ctk.CTkOptionMenu(
            details,
            values=list(zone_options),
            variable=ctk.StringVar(value=current_zone_label),
            fg_color=PRIMARY_COLOR,
            button_color=PRIMARY_HOVER_COLOR,
            button_hover_color=PRIMARY_HOVER_COLOR,
            dropdown_fg_color=SURFACE_COLOR,
            dropdown_text_color=TEXT_COLOR,
        )
        zone_menu.grid(row=24, column=0, sticky="ew", pady=(0, 8))

        current_zone_id = order["zone_id"]
        courier_values, courier_options = self._courier_choices_for_order(
            {
                "zone_id": current_zone_id,
                "courier_phone": order["courier_phone"],
            },
            couriers,
        )
        courier_labels = {
            phone: label
            for label, phone in courier_options.items()
            if phone is not None
        }
        current_courier_phone = order["courier_phone"]
        if current_courier_phone:
            current_courier_label = courier_labels.get(
                str(current_courier_phone),
                "— Не назначен —",
            )
        else:
            zone_default = next(
                (
                    label
                    for label in courier_values
                    if label != "— Не назначен —"
                    and " · зона" in label
                ),
                None,
            )
            current_courier_label = zone_default or "— Не назначен —"
        ctk.CTkLabel(
            details,
            text="Назначенный курьер",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=MUTED_COLOR,
        ).grid(row=25, column=0, sticky="w", pady=(8, 3))
        courier_menu = ctk.CTkOptionMenu(
            details,
            values=courier_values,
            variable=ctk.StringVar(value=current_courier_label),
            fg_color=PRIMARY_COLOR,
            button_color=PRIMARY_HOVER_COLOR,
            button_hover_color=PRIMARY_HOVER_COLOR,
            dropdown_fg_color=SURFACE_COLOR,
            dropdown_text_color=TEXT_COLOR,
        )
        courier_menu.grid(row=26, column=0, sticky="ew", pady=(0, 8))

        def update_courier_choices(zone_label):
            previous_phone = courier_options.get(courier_menu.get())
            values, options = self._courier_choices_for_order(
                {
                    "zone_id": zone_options[zone_label],
                    "courier_phone": order["courier_phone"],
                },
                couriers,
            )
            courier_options.clear()
            courier_options.update(options)
            courier_menu.configure(values=values)
            selected = (
                next(
                    (
                        label
                        for label, phone in courier_options.items()
                        if phone == previous_phone
                    ),
                    None,
                )
                if previous_phone is not None
                else None
            )
            if selected is None:
                selected = next(
                    (
                        label
                        for label in values
                        if label != "— Не назначен —" and " · зона" in label
                    ),
                    "— Не назначен —",
                )
            courier_menu.set(selected)

        zone_menu.configure(command=update_courier_choices)

        if order.get("courier_phone"):
            ctk.CTkButton(
                details,
                text="Отправить заказ курьеру ещё раз",
                height=34,
                fg_color=PRIMARY_COLOR,
                hover_color=PRIMARY_HOVER_COLOR,
                text_color=SURFACE_COLOR,
                command=partial(
                    self._notify_courier_order_assignment,
                    int(order_id),
                ),
            ).grid(row=29, column=0, sticky="ew", pady=(2, 4))

        buttons = ctk.CTkFrame(details, fg_color="transparent")
        buttons.grid(row=30, column=0, sticky="ew", pady=(10, 8))

        details_save_button = None

        def save_details():
            try:
                try:
                    order_date_value = datetime.strptime(
                        order_date_entry.get().strip(),
                        "%d.%m.%Y",
                    ).date()
                except ValueError as error:
                    raise ValueError(
                        "Укажите дату в формате ДД.ММ.ГГГГ."
                    ) from error
                courier_phone = courier_options[courier_menu.get()]
                order_values = {
                    "recipient": recipient_entry.get(),
                    "phone": phone_entry.get(),
                    "street_address": address_entry.get(),
                    "floor": floor_entry.get(),
                    "apartment": apartment_entry.get(),
                    "intercom": intercom_entry.get(),
                    "order_date": order_date_value,
                    "delivery_time": get_delivery_time(),
                    "delivery_time_end": get_delivery_time_end(),
                    "comment": comment_entry.get("1.0", "end"),
                    "courier_phone": courier_phone,
                    "zone_id": zone_options[zone_menu.get()],
                }
            except ValueError as error:
                messagebox.showerror(
                    "Не удалось сохранить заказ",
                    str(error),
                    parent=self,
                )
                return

            def save_failed(error):
                if details_save_button is not None and details_save_button.winfo_exists():
                    details_save_button.configure(state="normal", text="Сохранить изменения")
                if isinstance(error, sqlite3.Error):
                    self.database_error = error
                    self._set_database_status(error)
                messagebox.showerror(
                    "Не удалось сохранить заказ",
                    str(error),
                    parent=self,
                )

            def save_succeeded(courier_changed):
                if details_save_button is not None and details_save_button.winfo_exists():
                    details_save_button.configure(state="normal", text="Сохранить изменения")
                if self._side_panel is details_panel:
                    self._close_side_panel()
                self.load_orders()
                if courier_changed and courier_phone is not None:
                    self._notify_courier_order_assignment(int(order_id))

            store = self.order_store
            details_save_button.configure(state="disabled", text="Сохранение...")
            self._run_background_task(
                lambda: store.update_order(int(order_id), **order_values),
                save_succeeded,
                save_failed,
            )

        ctk.CTkButton(
            buttons,
            text="Закрыть",
            width=110,
            height=38,
            fg_color="#E8ECE8",
            hover_color="#DCE3DC",
            text_color=TEXT_COLOR,
            command=self._close_side_panel,
        ).pack(side="right", padx=(8, 0))
        details_save_button = ctk.CTkButton(
            buttons,
            text="Сохранить изменения",
            height=38,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            command=save_details,
        )
        details_save_button.pack(side="right")
        ctk.CTkButton(
            buttons,
            text="Удалить заказ",
            height=38,
            fg_color="#B85549",
            hover_color="#9F443A",
            text_color=SURFACE_COLOR,
            command=partial(
                self._delete_order_permanently,
                int(order_id),
                str(order["order_no"]),
            ),
        ).pack(side="left")

    def _open_navigation_link(self, url):
        def failed(error):
            messagebox.showerror(
                "Не удалось открыть навигатор",
                f"Не удалось открыть браузер: {error}\nОткройте ссылку вручную:\n{url}",
                parent=self,
            )

        def opened(success):
            if not success:
                failed("система не подтвердила запуск браузера")

        self._run_background_task(
            lambda: webbrowser.open(url),
            opened,
            failed,
        )

    def _notify_courier_order_assignment(self, order_id):
        if self.telegram_bot is None:
            logging.getLogger(__name__).warning(
                "Could not notify courier for order %s: Telegram bot is unavailable",
                order_id,
            )
            return

        def send_notification():
            try:
                sent = self.telegram_bot.send_order_assignment(order_id)
            except (
                requests.RequestException,
                sqlite3.Error,
                TelegramAPIError,
                TelegramConflictError,
            ) as error:
                logging.getLogger(__name__).exception(
                    "Could not notify courier for order %s: %s",
                    order_id,
                    error,
                )
                return

            if not sent:
                logging.getLogger(__name__).warning(
                    "Could not notify courier for order %s: courier has no linked Telegram account",
                    order_id,
                )

        self._background_executor.submit(send_notification)

    def _delete_order_permanently(self, order_id, order_no):
        if self.order_store is None:
            messagebox.showerror(
                "Не удалось удалить заказ",
                f"База данных недоступна: {self.database_error}",
                parent=self,
            )
            return
        if not messagebox.askyesno(
            "Удалить заказ",
            (
                f"Удалить заказ {order_no} навсегда?\n\n"
                "Это действие нельзя отменить."
            ),
            parent=self,
        ):
            return

        store = self.order_store
        panel = self._side_panel

        def failed(error):
            if isinstance(error, sqlite3.Error):
                self.database_error = error
                self._set_database_status(error)
            messagebox.showerror(
                "Не удалось удалить заказ",
                str(error),
                parent=self,
            )

        def succeeded(_result):
            if self._side_panel is panel and panel is not None:
                self._close_side_panel()
            self.load_orders()

        self._run_background_task(
            lambda: store.delete_order(order_id),
            succeeded,
            failed,
        )

    def _add_courier(self):
        if self.order_store is None:
            messagebox.showerror(
                "Не удалось добавить курьера",
                f"База данных недоступна: {self.database_error}",
                parent=self,
            )
            return
        name = self.courier_name_entry.get()
        phone = self.courier_phone_entry.get()
        store = self.order_store

        def failed(error):
            if isinstance(error, sqlite3.Error):
                self.database_error = error
                self._set_database_status(error)
            messagebox.showerror("Не удалось добавить курьера", str(error), parent=self)

        def succeeded(_result):
            self.courier_name_entry.delete(0, "end")
            self.courier_phone_entry.delete(0, "end")
            self.load_orders()

        self._run_background_task(
            lambda: store.add_courier(name, phone),
            succeeded,
            failed,
        )

    def _archive_courier(self, courier_id, courier_name):
        if self.order_store is None:
            messagebox.showerror(
                "Не удалось архивировать курьера",
                f"База данных недоступна: {self.database_error}",
                parent=self,
            )
            return
        if not messagebox.askyesno(
            "Архивировать курьера",
            (
                f"Архивировать курьера «{courier_name}»?\n\n"
                "Он исчезнет из новых назначений. Заказы, история и "
                "привязка Telegram сохранятся."
            ),
            parent=self,
        ):
            return

        store = self.order_store

        def failed(error):
            if isinstance(error, sqlite3.Error):
                self.database_error = error
                self._set_database_status(error)
            messagebox.showerror(
                "Не удалось архивировать курьера",
                str(error),
                parent=self,
            )

        self._run_background_task(
            lambda: store.archive_courier(courier_id),
            lambda _result: self._refresh_courier_views(),
            failed,
        )

    def _restore_courier(self, courier_id):
        if self.order_store is None:
            messagebox.showerror(
                "Не удалось восстановить курьера",
                f"База данных недоступна: {self.database_error}",
                parent=self,
            )
            return

        store = self.order_store

        def failed(error):
            if isinstance(error, sqlite3.Error):
                self.database_error = error
                self._set_database_status(error)
            messagebox.showerror(
                "Не удалось восстановить курьера",
                str(error),
                parent=self,
            )

        self._run_background_task(
            lambda: store.restore_courier(courier_id),
            lambda _result: self._refresh_courier_views(),
            failed,
        )

    def _delete_courier_permanently(self, courier_id, courier_name):
        if self.order_store is None:
            messagebox.showerror(
                "Не удалось удалить курьера",
                f"База данных недоступна: {self.database_error}",
                parent=self,
            )
            return
        if not messagebox.askyesno(
            "Удалить курьера навсегда",
            (
                f"Полностью удалить курьера «{courier_name}»?\n\n"
                "Активные заказы будут сняты с курьера и возвращены "
                "в статус «Новый». Назначения зон и привязка Telegram "
                "удалятся. Заказы и суммы выплат останутся в базе, но "
                "история больше не будет связана с этим курьером.\n\n"
                "Это действие нельзя отменить."
            ),
            parent=self,
        ):
            return

        store = self.order_store

        def failed(error):
            if isinstance(error, sqlite3.Error):
                self.database_error = error
                self._set_database_status(error)
            messagebox.showerror(
                "Не удалось удалить курьера",
                str(error),
                parent=self,
            )

        self._run_background_task(
            lambda: store.delete_courier(courier_id),
            lambda _result: self._refresh_courier_views(),
            failed,
        )

    def _refresh_courier_views(self):
        self.load_orders()
        self._refresh_zone_assignments()

    def _render_couriers_table(self):
        for child in self.couriers_frame.winfo_children():
            child.destroy()

        for courier in self.couriers:
            row = ctk.CTkFrame(
                self.couriers_frame,
                fg_color="transparent",
                corner_radius=8,
            )
            row.pack(fill="x", padx=8, pady=4)
            for column, weight in enumerate(self.courier_column_weights):
                row.grid_columnconfigure(
                    column,
                    weight=int(weight * 10),
                    uniform="courier_columns",
                )

            courier_id = int(courier["id"])
            telegram_username = courier.get("telegram_username")
            telegram_chat_id = courier.get("telegram_chat_id")
            is_active = bool(courier.get("is_active", 1))
            telegram_label = (
                f"@{telegram_username}"
                if telegram_chat_id and telegram_username
                else "Подключён"
                if telegram_chat_id
                else "Не подключён"
            )
            ctk.CTkButton(
                row,
                text=str(courier["name"]),
                fg_color="transparent",
                hover_color="#EEF3EE",
                text_color=TEXT_COLOR,
                anchor="w",
                command=lambda courier_id=courier_id, name=str(courier["name"]): (
                    self._open_courier_history(courier_id, name)
                ),
            ).grid(row=0, column=0, sticky="ew", padx=6, pady=4)

            for column, value in enumerate((courier["phone"], telegram_label), start=1):
                ctk.CTkLabel(
                    row,
                    text=str(value),
                    text_color=TEXT_COLOR,
                    anchor="w",
                    wraplength=200,
                ).grid(row=0, column=column, sticky="ew", padx=10, pady=10)

            if is_active:
                ctk.CTkButton(
                    row,
                    text="Переподключить" if telegram_chat_id else "Подключить",
                    height=32,
                    corner_radius=8,
                    fg_color=PRIMARY_COLOR,
                    hover_color=PRIMARY_HOVER_COLOR,
                    text_color=SURFACE_COLOR,
                    command=lambda selected_id=courier_id: (
                        self._create_telegram_link_code(selected_id)
                    ),
                ).grid(row=0, column=3, sticky="ew", padx=8, pady=6)
            else:
                ctk.CTkLabel(
                    row,
                    text="В архиве",
                    text_color=MUTED_COLOR,
                    anchor="w",
                ).grid(row=0, column=3, sticky="ew", padx=10, pady=10)

            courier_name = str(courier["name"])
            action_command = (
                partial(self._archive_courier, courier_id, courier_name)
                if is_active
                else partial(self._restore_courier, courier_id)
            )
            ctk.CTkButton(
                row,
                text="В архив" if is_active else "Восстановить",
                height=32,
                corner_radius=8,
                fg_color="#F3E2DF" if is_active else "#E8ECE8",
                hover_color="#EBD1CC" if is_active else "#DCE3DC",
                text_color="#8A3B31" if is_active else TEXT_COLOR,
                command=action_command,
            ).grid(row=0, column=4, sticky="ew", padx=8, pady=6)

            ctk.CTkButton(
                row,
                text="Удалить",
                height=32,
                corner_radius=8,
                fg_color="#B85549",
                hover_color="#9F443A",
                text_color=SURFACE_COLOR,
                command=partial(
                    self._delete_courier_permanently,
                    courier_id,
                    courier_name,
                ),
            ).grid(row=0, column=5, sticky="ew", padx=8, pady=6)

    @staticmethod
    def _parse_payment_amount(value: str) -> int | None:
        normalized = value.strip().replace("\u00a0", "").replace(" ", "")
        normalized = normalized.replace(",", ".")
        if not normalized:
            return None

        try:
            amount = Decimal(normalized)
        except InvalidOperation as error:
            raise ValueError("Введите сумму числом, например 250 или 250,50.") from error
        if not amount.is_finite() or amount < 0:
            raise ValueError("Сумма должна быть неотрицательным числом.")
        if amount > Decimal("9999999.99"):
            raise ValueError("Максимальная сумма за заказ — 9 999 999,99 ₽.")
        try:
            has_fractional_kopecks = amount != amount.quantize(Decimal("0.01"))
        except InvalidOperation as error:
            raise ValueError(
                "Укажите сумму не более чем с двумя знаками после запятой."
            ) from error
        if has_fractional_kopecks:
            raise ValueError("Укажите не более двух знаков после запятой.")
        return int(amount * 100)

    @staticmethod
    def _format_payment_amount(amount_kopecks: int | None) -> str:
        if amount_kopecks is None:
            return ""
        rubles, kopecks = divmod(amount_kopecks, 100)
        return f"{rubles:,}".replace(",", " ") + f",{kopecks:02d}"

    def _open_courier_history(self, courier_id: int, courier_name: str):
        if self.order_store is None:
            messagebox.showerror(
                "База данных недоступна",
                f"Не удалось открыть историю: {self.database_error}",
                parent=self,
            )
            return

        panel_content = self._open_side_panel(
            f"История доставок — {courier_name}",
            930,
        )

        controls = ctk.CTkFrame(panel_content, fg_color="transparent")
        controls.pack(fill="x", pady=(0, 8))
        ctk.CTkLabel(
            controls,
            text="Дата доставки",
            font=ctk.CTkFont(size=12),
            text_color=MUTED_COLOR,
        ).pack(side="left", padx=(0, 8))
        selected_day = date.today()
        date_entry = ctk.CTkEntry(controls, width=145, height=36)
        date_entry.insert(0, selected_day.strftime("%d.%m.%Y"))
        date_entry.pack(side="left", padx=(0, 8))

        history_orders: list[dict[str, object]] = []
        payment_entries: dict[int, ctk.CTkEntry] = {}
        history_load_generation = 0
        history_render_generation = 0
        history_save_in_progress = False
        history_load_in_progress = False
        history_load_future = None
        totals_label = ctk.CTkLabel(
            controls,
            text="",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=TEXT_COLOR,
            anchor="w",
        )
        totals_label.pack(side="left", fill="x", expand=True, padx=8)
        feedback_label = ctk.CTkLabel(
            controls,
            text="",
            font=ctk.CTkFont(size=11),
            text_color=SUCCESS_COLOR,
        )
        feedback_label.pack(side="left", padx=8)

        table_header = ctk.CTkFrame(
            panel_content,
            fg_color="#EEF3EE",
            corner_radius=8,
        )
        table_header.pack(fill="x", pady=(4, 4))
        column_weights = (1.0, 1.4, 2.4, 1.0, 1.2)
        titles = ("Номер заказа", "Получатель", "Адрес", "Сумма, ₽", "Оплата")
        for column, weight in enumerate(column_weights):
            table_header.grid_columnconfigure(
                column,
                weight=int(weight * 10),
                uniform="history_columns",
            )
        for column, title in enumerate(titles):
            ctk.CTkLabel(
                table_header,
                text=title,
                font=ctk.CTkFont(size=12, weight="bold"),
                text_color=TEXT_COLOR,
                anchor="w",
            ).grid(row=0, column=column, sticky="ew", padx=10, pady=10)

        history_frame = self._create_scrollable_frame(
            panel_content,
            fg_color=SURFACE_COLOR,
            corner_radius=12,
            border_width=1,
            border_color=BORDER_COLOR,
        )
        history_frame.pack(fill="both", expand=True, pady=(0, 8))

        def money_text(amount_kopecks: int) -> str:
            return f"{self._format_payment_amount(amount_kopecks)} ₽"

        def update_totals(_event=None):
            total = 0
            paid = 0
            missing = 0
            invalid = 0
            for order in history_orders:
                entry = payment_entries.get(int(order["id"]))
                if entry is None:
                    continue
                try:
                    amount = self._parse_payment_amount(entry.get())
                except ValueError:
                    invalid += 1
                    continue
                if amount is None:
                    missing += 1
                    continue
                total += amount
                if order["is_paid"]:
                    paid += amount

            unpaid = total - paid
            totals_label.configure(
                text=(
                    f"Всего: {money_text(total)}   "
                    f"Оплачено: {money_text(paid)}   "
                    f"Остаток: {money_text(unpaid)}"
                )
            )
            details = []
            if missing:
                details.append(f"без суммы: {missing}")
            if invalid:
                details.append(f"проверьте ввод: {invalid}")
            feedback_label.configure(
                text=" · ".join(details),
                text_color=ERROR_COLOR if invalid else MUTED_COLOR,
            )

        def render_history():
            nonlocal history_render_generation
            history_render_generation += 1
            generation = history_render_generation
            old_children = history_frame.winfo_children()
            payment_entries.clear()

            if not history_orders:
                def clear_empty_history(start_index):
                    if generation != history_render_generation:
                        return
                    end_index = min(start_index + 20, len(old_children))
                    for child in old_children[start_index:end_index]:
                        child.destroy()
                    if end_index < len(old_children):
                        self.after(
                            1,
                            lambda next_index=end_index: clear_empty_history(
                                next_index
                            ),
                        )
                    elif history_frame.winfo_exists():
                        ctk.CTkLabel(
                            history_frame,
                            text="За выбранную дату доставленных заказов нет.",
                            font=ctk.CTkFont(size=14),
                            text_color=MUTED_COLOR,
                        ).pack(pady=24)
                        update_totals()

                clear_empty_history(0)
                return

            def destroy_batch(start_index):
                if generation != history_render_generation:
                    return
                end_index = min(start_index + 20, len(old_children))
                for child in old_children[start_index:end_index]:
                    child.destroy()
                if end_index < len(old_children):
                    self.after(
                        1,
                        lambda next_index=end_index: destroy_batch(next_index),
                    )
                else:
                    render_batch(0)

            def render_batch(start_index):
                if (
                    generation != history_render_generation
                    or not history_frame.winfo_exists()
                ):
                    return
                end_index = min(start_index + 4, len(history_orders))
                for row_index in range(start_index, end_index):
                    order = history_orders[row_index]
                    row = ctk.CTkFrame(
                        history_frame,
                        fg_color="#FAFCFA" if row_index % 2 == 0 else SURFACE_COLOR,
                        corner_radius=8,
                    )
                    row.pack(fill="x", padx=4, pady=3)
                    for column, weight in enumerate(column_weights):
                        row.grid_columnconfigure(
                            column,
                            weight=int(weight * 10),
                            uniform="history_columns",
                        )

                    for column, value in enumerate(
                        (
                            order["order_no"],
                            order["recipient"],
                            order["street_address"],
                        )
                    ):
                        ctk.CTkLabel(
                            row,
                            text=str(value or "—"),
                            font=ctk.CTkFont(size=12),
                            text_color=TEXT_COLOR,
                            anchor="w",
                            justify="left",
                            wraplength=250 if column == 2 else 160,
                        ).grid(
                            row=0,
                            column=column,
                            sticky="ew",
                            padx=10,
                            pady=10,
                        )

                    order_id = int(order["id"])
                    amount_entry = ctk.CTkEntry(
                        row,
                        width=110,
                        height=32,
                        placeholder_text="Например, 250",
                    )
                    amount_entry.insert(
                        0,
                        self._format_payment_amount(
                            order["delivery_fee_kopecks"]
                        ),
                    )
                    amount_entry.bind("<KeyRelease>", update_totals)
                    amount_entry.grid(
                        row=0,
                        column=3,
                        sticky="ew",
                        padx=8,
                        pady=6,
                    )
                    payment_entries[order_id] = amount_entry

                    is_paid = bool(order["is_paid"])
                    ctk.CTkButton(
                        row,
                        text="Оплачено" if is_paid else "Не оплачено",
                        height=32,
                        fg_color=PRIMARY_COLOR if is_paid else "#B38732",
                        hover_color=PRIMARY_HOVER_COLOR if is_paid else "#956F28",
                        text_color=SURFACE_COLOR,
                        command=lambda item_id=order_id, paid=not is_paid: (
                            toggle_payment_status(item_id, paid)
                        ),
                    ).grid(row=0, column=4, sticky="ew", padx=8, pady=6)

                if end_index < len(history_orders):
                    self.after(
                        1,
                        lambda next_index=end_index: render_batch(next_index),
                    )
                else:
                    update_totals()

            destroy_batch(0)

        def load_history(target_day: date):
            nonlocal history_load_generation, history_render_generation
            nonlocal history_load_future, history_load_in_progress
            history_load_generation += 1
            history_render_generation += 1
            generation = history_load_generation
            history_load_in_progress = True
            if history_load_future is not None:
                history_load_future.cancel()
            store = self.order_store

            def loaded(orders):
                nonlocal selected_day, history_orders, history_load_in_progress
                if (
                    generation != history_load_generation
                    or not panel_content.winfo_exists()
                ):
                    return
                history_load_in_progress = False
                selected_day = target_day
                history_orders = orders
                date_entry.delete(0, "end")
                date_entry.insert(0, selected_day.strftime("%d.%m.%Y"))
                feedback_label.configure(text="")
                render_history()

            def failed(error):
                nonlocal history_load_in_progress
                if generation != history_load_generation:
                    return
                history_load_in_progress = False
                if isinstance(error, sqlite3.Error):
                    self.database_error = error
                    self._set_database_status(error)
                messagebox.showerror(
                    "Не удалось загрузить историю",
                    str(error),
                    parent=self,
                )

            history_load_future = self._run_background_task(
                lambda: store.list_courier_delivery_history(courier_id, target_day),
                loaded,
                failed,
            )

        def save_amounts(*, reload: bool = True, on_saved=None):
            nonlocal history_save_in_progress
            if history_save_in_progress:
                feedback_label.configure(
                    text="Сохранение уже выполняется",
                    text_color=MUTED_COLOR,
                )
                return
            if history_load_in_progress:
                feedback_label.configure(
                    text="Дождитесь загрузки истории",
                    text_color=MUTED_COLOR,
                )
                return
            amounts: dict[int, int | None] = {}
            try:
                for order in history_orders:
                    order_id = int(order["id"])
                    amounts[order_id] = self._parse_payment_amount(
                        payment_entries[order_id].get()
                    )
            except ValueError as error:
                messagebox.showerror(
                    "Не удалось сохранить суммы",
                    str(error),
                    parent=self,
                )
                return

            history_save_in_progress = True
            store = self.order_store
            target_day = selected_day

            def failed(error):
                nonlocal history_save_in_progress
                history_save_in_progress = False
                if isinstance(error, sqlite3.Error):
                    self.database_error = error
                    self._set_database_status(error)
                messagebox.showerror(
                    "Не удалось сохранить суммы",
                    str(error),
                    parent=self,
                )

            def succeeded(_result):
                nonlocal history_save_in_progress
                history_save_in_progress = False
                if not panel_content.winfo_exists():
                    return
                for order in history_orders:
                    order["delivery_fee_kopecks"] = amounts[int(order["id"])]
                update_totals()
                if on_saved is not None:
                    on_saved()
                elif reload:
                    load_history(target_day)
                else:
                    feedback_label.configure(
                        text="Суммы сохранены",
                        text_color=SUCCESS_COLOR,
                    )

            self._run_background_task(
                lambda: store.save_courier_delivery_amounts(
                    courier_id,
                    target_day,
                    amounts,
                ),
                succeeded,
                failed,
            )

        def toggle_payment_status(order_id: int, is_paid: bool):
            def set_paid():
                store = self.order_store

                def failed(error):
                    if isinstance(error, sqlite3.Error):
                        self.database_error = error
                        self._set_database_status(error)
                    messagebox.showerror(
                        "Не удалось изменить оплату",
                        str(error),
                        parent=self,
                    )

                self._run_background_task(
                    lambda: store.set_courier_delivery_paid(
                        order_id,
                        courier_id,
                        is_paid,
                    ),
                    lambda _result: load_history(selected_day),
                    failed,
                )

            save_amounts(reload=False, on_saved=set_paid)

        def show_selected_date(_event=None):
            try:
                target_day = datetime.strptime(
                    date_entry.get().strip(),
                    "%d.%m.%Y",
                ).date()
            except ValueError:
                messagebox.showerror(
                    "Некорректная дата",
                    "Введите дату в формате ДД.ММ.ГГГГ.",
                    parent=self,
                )
                return
            save_amounts(
                reload=False,
                on_saved=lambda: load_history(target_day),
            )

        ctk.CTkButton(
            controls,
            text="Показать",
            width=100,
            height=36,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            command=show_selected_date,
        ).pack(side="left", padx=(0, 8))
        date_entry.bind("<Return>", show_selected_date)

        ctk.CTkButton(
            panel_content,
            text="Сохранить суммы",
            height=38,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER_COLOR,
            text_color=SURFACE_COLOR,
            command=save_amounts,
        ).pack(fill="x", pady=(0, 2))

        load_history(selected_day)

    def _create_telegram_link_code(self, courier_id):
        if self.order_store is None:
            messagebox.showerror(
                "База данных недоступна",
                f"Не удалось создать код: {self.database_error}",
                parent=self,
            )
            return
        if self.telegram_bot is None:
            messagebox.showerror(
                "Telegram-бот не подключён",
                "Добавьте TELEGRAM_BOT_TOKEN в Config/.env и перезапустите приложение.",
                parent=self,
            )
            return

        def failed(error):
            if isinstance(error, sqlite3.Error):
                self.database_error = error
                self._set_database_status(error)
            messagebox.showerror("Не удалось создать код", str(error), parent=self)

        def succeeded(code):
            messagebox.showinfo(
                "Подключение Telegram",
                "Передайте курьеру эту инструкцию:\n\n"
                f"1. Откройте Telegram-бота {self.telegram_username or 'доставки'}.\n"
                "2. Отправьте команду /start.\n"
                "3. Когда бот попросит код, отправьте:\n"
                f"{code}\n\n"
                "Код состоит из 6 цифр, одноразовый и действует 15 минут.",
                parent=self,
            )

        store = self.order_store
        self._run_background_task(
            lambda: store.create_telegram_link_code(courier_id),
            succeeded,
            failed,
        )

    def _start_telegram_bot(self):
        if self.telegram_stop_event.is_set():
            return
        if self.order_store is None:
            self._set_telegram_status(
                "Telegram-бот не запущен: сначала подключите базу данных",
                False,
            )
            return

        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.active_telegram_token = token
        if not token:
            self.telegram_bot = None
            self._set_telegram_status(
                "Telegram-бот не настроен: добавьте TELEGRAM_BOT_TOKEN в Config/.env",
                False,
            )
            return
        if self.telegram_thread is not None and self.telegram_thread.is_alive():
            return

        self.telegram_bot = TelegramBot(
            token,
            self.order_store,
            on_courier_linked=self._queue_courier_refresh,
            on_order_updated=self._queue_order_refresh,
        )
        self.telegram_bot_stop_event = threading.Event()
        generation = self._telegram_restart_generation
        self.telegram_thread = threading.Thread(
            target=self.telegram_bot.run,
            args=(
                self.telegram_bot_stop_event,
                lambda text, connected: self._queue_telegram_status(
                    text,
                    connected,
                    generation,
                ),
            ),
            name="telegram-polling",
            daemon=True,
        )
        self.telegram_thread.start()

    def _restart_telegram_bot(self):
        if self.telegram_stop_event.is_set():
            return
        self._telegram_restart_generation += 1
        generation = self._telegram_restart_generation
        old_thread = self.telegram_thread
        self.telegram_bot_stop_event.set()
        self.telegram_bot = None
        self.telegram_username = None
        if old_thread is None or not old_thread.is_alive():
            self.telegram_thread = None
            self._start_telegram_bot()
            return

        self._set_telegram_status(
            "Применяю настройки Telegram; ожидаю завершения текущего запроса",
            False,
        )
        threading.Thread(
            target=self._wait_for_telegram_bot_stop,
            args=(old_thread, generation),
            name="telegram-restart-wait",
            daemon=True,
        ).start()

    def _wait_for_telegram_bot_stop(self, old_thread, generation):
        old_thread.join(timeout=40)
        if (
            self.telegram_stop_event.is_set()
            or generation != self._telegram_restart_generation
        ):
            return
        if old_thread.is_alive():
            self._background_ui_updates.put(
                lambda: self._set_telegram_status(
                    "Не удалось остановить старый запрос Telegram. "
                    "Новый бот не запущен, чтобы избежать двух polling-сессий.",
                    False,
                )
            )
            return
        self._background_ui_updates.put(self._start_telegram_bot)

    def _queue_telegram_status(self, text, connected, generation=None):
        if self.telegram_stop_event.is_set():
            return
        if (
            generation is not None
            and generation != self._telegram_restart_generation
        ):
            return
        self._background_ui_updates.put(
            lambda status=text, is_connected=connected: self._set_telegram_status(
                status, is_connected
            )
        )

    def _queue_courier_refresh(self):
        if not self.telegram_stop_event.is_set():
            self._background_ui_updates.put(self._refresh_couriers)

    def _queue_order_refresh(self):
        if not self.telegram_stop_event.is_set():
            self._background_ui_updates.put(self.load_orders)

    def _process_background_ui_updates(self):
        if self.telegram_stop_event.is_set():
            return

        self.after(30, self._process_background_ui_updates)
        deadline = time.monotonic() + 0.008
        processed = 0
        while processed < 100 and time.monotonic() < deadline:
            try:
                update = self._background_ui_updates.get_nowait()
            except queue.Empty:
                break
            update()
            processed += 1

    def _refresh_couriers(self):
        if self.order_store is None:
            return
        self._courier_refresh_generation += 1
        generation = self._courier_refresh_generation
        if self._courier_refresh_future is not None:
            self._courier_refresh_future.cancel()
        store = self.order_store

        def loaded(couriers):
            if generation != self._courier_refresh_generation:
                return
            self.couriers = couriers
            self._render_couriers_table()

        def failed(error):
            if generation != self._courier_refresh_generation:
                return
            if isinstance(error, sqlite3.Error):
                self.database_error = error
                self._set_database_status(error)
            logging.exception(
                "Could not refresh couriers",
                exc_info=(type(error), error, error.__traceback__),
            )

        self._courier_refresh_future = self._run_background_task(
            lambda: store.list_couriers(include_archived=True),
            loaded,
            failed,
        )

    def _set_telegram_status(self, text, connected):
        color = SUCCESS_COLOR if connected else ERROR_COLOR
        self.telegram_status_dot.configure(text_color=color)
        self.telegram_status_label.configure(
            text=text,
            text_color=color,
        )
        if connected and self.telegram_bot:
            self.telegram_username = self.telegram_bot.username

    def _run_retention_cleanup(self):
        if self.order_store is not None:
            store = self.order_store

            def cleanup_succeeded(removed):
                logging.info(
                    "Retention cleanup removed personal data from %s orders "
                    "and %s archived couriers",
                    removed["orders"],
                    removed["couriers"],
                )

            def cleanup_failed(error):
                logging.error(
                    "Could not remove expired personal data: %s",
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )
                messagebox.showwarning(
                    "Не удалось удалить данные",
                    f"Очистка данных по сроку хранения не выполнена: {error}",
                    parent=self,
                )

            self._run_background_task(
                store.purge_expired_personal_data,
                cleanup_succeeded,
                cleanup_failed,
            )
        self.after(24 * 60 * 60 * 1000, self._run_retention_cleanup)

    def _on_close(self):
        self.telegram_stop_event.set()
        self.telegram_bot_stop_event.set()
        self._database_initialization_generation += 1
        self._background_executor.shutdown(wait=False, cancel_futures=True)
        if self.zone_map_server is not None:
            self.zone_map_server.close()
        self.destroy()


# ==============================
# ЗАПУСК ПРИЛОЖЕНИЯ
# ==============================

if __name__ == "__main__":

    app = App()
    app.mainloop()
