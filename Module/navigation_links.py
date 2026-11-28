import math
from collections.abc import Mapping
from urllib.parse import quote, urlencode

from Module.order_processing import ADDRESS_PREFIX


def build_navigation_links(order: Mapping[str, object]) -> dict[str, str]:
    address = str(order.get("street_address") or "").strip()
    if address:
        if not address.casefold().startswith(ADDRESS_PREFIX.casefold()):
            address = f"{ADDRESS_PREFIX}, {address}"
        destination = address
        yandex_destination = f"~{address}"
        two_gis_url = f"https://2gis.ru/search/{quote(address, safe='')}"
    else:
        latitude = _coordinate(order.get("latitude"), -90, 90)
        longitude = _coordinate(order.get("longitude"), -180, 180)
        if latitude is None or longitude is None:
            return {}
        destination = f"{latitude},{longitude}"
        longitude_latitude = f"{longitude},{latitude}"
        yandex_destination = f"~{destination}"
        two_gis_url = (
            f"https://2gis.ru/routeSearch/rsType/car/to/{longitude_latitude}"
        )

    return {
        "2ГИС": two_gis_url,
        "Google Maps": "https://www.google.com/maps/dir/?"
        + urlencode({"api": "1", "destination": destination, "travelmode": "driving"}),
        "Яндекс.Навигатор": "https://yandex.ru/maps/?"
        + urlencode({"rtext": yandex_destination, "rtt": "auto"}),
    }


def _coordinate(value: object, minimum: int, maximum: int) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        coordinate = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(coordinate) or not minimum <= coordinate <= maximum:
        return None
    return coordinate
