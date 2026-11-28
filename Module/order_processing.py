from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

ORDER_COLUMN_HEADERS = (
    "Номер заказа",
    "Получатель",
    "Номер телефона",
    "Адрес",
    "Зона",
    "Время доставки",
    "Статус доставки",
    "Комментарий",
    "Курьер",
)

EMPTY_VALUE = "—"
ADDRESS_PREFIX = "Кировская область, Киров"


@dataclass(frozen=True)
class OrderTableRow:
    order_id: str | None
    values: tuple[str, ...]


def _display_value(value: object, fallback: str = EMPTY_VALUE) -> str:
    if value is None:
        return fallback
    text = str(value).strip()
    return text or fallback


def _order_sort_key(order: Mapping[str, object]) -> tuple[bool, bool, int, str, int]:
    delivery_time = _display_value(order.get("delivery_time"), "")
    order_id = order.get("id")
    try:
        numeric_id = int(order_id) if order_id is not None else 0
    except (TypeError, ValueError):
        numeric_id = 0

    try:
        parsed_time = datetime.strptime(delivery_time, "%H:%M")
    except ValueError:
        invalid_time = bool(delivery_time)
        minutes_since_midnight = 0
    else:
        invalid_time = False
        minutes_since_midnight = parsed_time.hour * 60 + parsed_time.minute

    return (
        not bool(delivery_time),
        invalid_time,
        minutes_since_midnight,
        delivery_time,
        numeric_id,
    )


def format_address(order: Mapping[str, object]) -> str:
    street_address = _display_value(order.get("street_address"), "")
    if not street_address:
        return EMPTY_VALUE
    return f"{ADDRESS_PREFIX}, {street_address}"


def format_delivery_time(order: Mapping[str, object]) -> str:
    start = _display_value(order.get("delivery_time"), "")
    end = _display_value(order.get("delivery_time_end"), "")
    if start and end:
        return f"{start}–{end}"
    return start or end


def _prepare_row(order: Mapping[str, object]) -> OrderTableRow:
    order_id = _display_value(order.get("id"), "")
    return OrderTableRow(
        order_id=order_id or None,
        values=(
            _display_value(order.get("order_no")),
            _display_value(order.get("recipient")),
            _display_value(order.get("phone")),
            format_address(order),
            _display_value(order.get("zone_name")),
            _display_value(format_delivery_time(order)),
            _display_value(order.get("status"), "Не указан"),
            _display_value(order.get("comment")),
            _display_value(order.get("courier_name")),
        ),
    )


def prepare_orders(orders: Iterable[object]) -> list[OrderTableRow]:
    visible_orders = [
        order
        for order in orders
        if isinstance(order, Mapping)
    ]
    visible_orders.sort(key=_order_sort_key)
    return [_prepare_row(order) for order in visible_orders]


def filter_orders(orders: Iterable[object], query: str) -> list[object]:
    searchable_orders = [
        order
        for order in orders
        if isinstance(order, Mapping)
    ]
    normalized_query = query.strip().casefold()
    if not normalized_query:
        return searchable_orders

    query_digits = "".join(character for character in normalized_query if character.isdigit())
    matching_orders = []
    for order in searchable_orders:
        fields = (
            "order_no",
            "recipient",
            "phone",
            "street_address",
            "courier_name",
        )
        values = [
            str(order.get(field) or "")
            for field in fields
        ]
        if normalized_query in " ".join(values).casefold():
            matching_orders.append(order)
            continue

        phone_digits = "".join(
            character
            for character in str(order.get("phone") or "")
            if character.isdigit()
        )
        if query_digits and query_digits in phone_digits:
            matching_orders.append(order)

    return matching_orders
