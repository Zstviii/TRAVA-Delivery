import html
import math
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass

from Module.address_lookup import resolve_delivery_address


ALLOWED_DOMAINS = ("google.com", "google.ru", "yandex.ru", "2gis.ru")
MAX_RESPONSE_BYTES = 3_000_000
TIMEOUT_SECONDS = 20

LAT = r"(-?\d{1,2}(?:\.\d+)?)"
LON = r"(-?\d{1,3}(?:\.\d+)?)"
LAT_LON_PATTERNS = (
    (re.compile(r"@" + LAT + r"\s*,\s*" + LON), "lat,lon marker"),
    (re.compile(r"!3d" + LAT + r"!4d" + LON, re.IGNORECASE), "Google 3d/4d"),
)
LON_LAT_PATTERNS = (
    (
        re.compile(
            r"(?:[?&]|&amp;|\\u0026)(?:ll|pt)="
            + LON
            + r"(?:%2c|,|\\u002c)"
            + LAT,
            re.IGNORECASE,
        ),
        "ll/pt query (lon,lat)",
    ),
)
DESTINATION_QUERY_KEYS = {"destination"}


@dataclass(frozen=True)
class CoordinateCandidate:
    latitude: float
    longitude: float
    source: str


def _is_allowed_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        return (
            parsed.scheme == "https"
            and parsed.username is None
            and parsed.password is None
            and parsed.port in (None, 443)
            and any(
                hostname == domain or hostname.endswith("." + domain)
                for domain in ALLOWED_DOMAINS
            )
        )
    except ValueError:
        return False


class AllowedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        if not _is_allowed_url(new_url):
            raise urllib.error.URLError(
                "Redirect was blocked because it left the supported map domains."
            )
        return super().redirect_request(
            request, response, code, message, headers, new_url
        )


def _add_candidate(
    candidates: list[CoordinateCandidate],
    latitude: str | float,
    longitude: str | float,
    source: str,
) -> None:
    try:
        lat = float(latitude)
        lon = float(longitude)
    except (TypeError, ValueError):
        return
    if not math.isfinite(lat) or not math.isfinite(lon):
        return
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        return
    candidate = CoordinateCandidate(lat, lon, source)
    if not any(
        round(item.latitude, 6) == round(lat, 6)
        and round(item.longitude, 6) == round(lon, 6)
        for item in candidates
    ):
        candidates.append(candidate)


def _extract_candidates(text: str, source: str) -> list[CoordinateCandidate]:
    candidates: list[CoordinateCandidate] = []
    decoded = urllib.parse.unquote(html.unescape(text))

    for pattern, label in LAT_LON_PATTERNS:
        for match in pattern.finditer(decoded):
            _add_candidate(candidates, match.group(1), match.group(2), f"{source}: {label}")

    for pattern, label in LON_LAT_PATTERNS:
        for match in pattern.finditer(decoded):
            _add_candidate(candidates, match.group(2), match.group(1), f"{source}: {label}")

    parsed = urllib.parse.urlsplit(decoded)
    for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        normalized_key = key.casefold()
        if normalized_key not in DESTINATION_QUERY_KEYS:
            continue
        value = value.strip().lstrip("~")
        pair = re.fullmatch(
            r"\s*(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*",
            value,
        )
        if pair:
            _add_candidate(
                candidates,
                pair.group(1),
                pair.group(2),
                f"{source}: {normalized_key} query (lat,lon)",
            )

    return candidates


def _distance_metres(
    first: CoordinateCandidate, latitude: float, longitude: float
) -> float:
    earth_radius_metres = 6_371_000
    lat1 = math.radians(first.latitude)
    lat2 = math.radians(latitude)
    delta_lat = lat2 - lat1
    delta_lon = math.radians(longitude - first.longitude)
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
    )
    return 2 * earth_radius_metres * math.asin(min(1, math.sqrt(haversine)))


def _fetch_map_page(url: str) -> tuple[str, str, int, str, str]:
    opener = urllib.request.build_opener(AllowedRedirectHandler())
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "TRAVA-Delivery-coordinate-check/1.0"},
    )
    with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
        body = response.read(MAX_RESPONSE_BYTES)
        charset = response.headers.get_content_charset() or "utf-8"
        return (
            response.geturl(),
            body.decode(charset, errors="replace"),
            response.status,
            response.headers.get("Content-Type", "unknown"),
            response.headers.get("Content-Length", "unknown"),
        )


def _valid_map_url(url: str) -> bool:
    return _is_allowed_url(url)


def main() -> int:
    print("Вставьте ссылку на маршрут (Google Maps, Яндекс.Карты или 2ГИС):")
    url = input("> ").strip().strip("\"'")
    if not _valid_map_url(url):
        print(
            "Ошибка: нужна HTTPS-ссылка с домена Google Maps, Яндекс.Карт или 2ГИС."
        )
        return 2

    print("\nВведите тот же адрес, который указан в заказе:")
    address = input("> ").strip()
    if not address:
        print("Ошибка: адрес не указан.")
        return 2

    print("\nЗапрашиваю страницу карты (один запрос, без браузерной автоматизации)...")
    try:
        final_url, page, status, content_type, content_length = _fetch_map_page(url)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
        print(f"Не удалось получить страницу карты: {error}")
        return 1

    url_candidates = _extract_candidates(url, "ссылка")
    url_candidates.extend(_extract_candidates(final_url, "ссылка после редиректов"))
    page_candidates = _extract_candidates(page, "HTML-ответ")

    print(f"HTTP: {status}; Content-Type: {content_type}")
    print(f"Заявленный размер ответа: {content_length} байт")
    print(f"Ссылка после редиректов: {final_url}")
    print(f"Прочитано не более {MAX_RESPONSE_BYTES} байт ответа.")

    try:
        app_result = resolve_delivery_address(
            address,
            lambda _longitude, _latitude: (None, "unassigned"),
        )
    except (RuntimeError, ValueError) as error:
        print(f"\nDaData (логика приложения): ошибка: {error}")
        app_latitude = None
        app_longitude = None
    else:
        print("\nDaData (логика приложения):")
        print(f"  Нормализованный адрес: {app_result.normalized_address or '—'}")
        print(f"  Точность/статус: {app_result.zone_detection_status}")
        app_latitude = app_result.latitude
        app_longitude = app_result.longitude
        if app_latitude is None or app_longitude is None:
            print("  Координаты: не приняты приложением (низкая точность/нет данных)")
        else:
            print(f"  Широта: {app_latitude:.8f}")
            print(f"  Долгота: {app_longitude:.8f}")

    def print_candidates(
        title: str, candidates: Iterable[CoordinateCandidate]
    ) -> None:
        candidates = list(candidates)
        print(f"\n{title}:")
        if not candidates:
            print("  Координаты в этом источнике не найдены.")
            return
        for candidate in candidates[:20]:
            line = (
                f"  Широта: {candidate.latitude:.8f}, "
                f"долгота: {candidate.longitude:.8f} "
                f"({candidate.source})"
            )
            if app_latitude is not None and app_longitude is not None:
                distance = _distance_metres(
                    candidate, app_latitude, app_longitude
                )
                line += f"; расстояние до DaData: {distance:.1f} м"
            print(line)
        if len(candidates) > 20:
            print(f"  ...и ещё {len(candidates) - 20} кандидатов.")

    print_candidates("Кандидаты из URL", url_candidates)
    print_candidates("Кандидаты из HTML страницы", page_candidates)
    print(
        "\nВажно: найденные в HTML пары могут быть координатами карты или других "
        "объектов, а не адреса доставки. Сравните их с DaData и проверьте точку "
        "на карте."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
