import unittest
from urllib.parse import parse_qs, unquote, urlsplit

from Module.navigation_links import build_navigation_links


class NavigationLinkTests(unittest.TestCase):
    def test_uses_entered_address_even_when_coordinates_are_available(self):
        links = build_navigation_links(
            {
                "street_address": "Ленина, 10",
                "latitude": 58.601654,
                "longitude": 49.614905,
            }
        )
        expected_address = "Кировская область, Киров, Ленина, 10"

        self.assertEqual(
            unquote(urlsplit(links["2ГИС"]).path.removeprefix("/search/")),
            expected_address,
        )
        google_query = parse_qs(urlsplit(links["Google Maps"]).query)
        self.assertEqual(google_query["destination"], [expected_address])
        yandex_query = parse_qs(urlsplit(links["Яндекс.Навигатор"]).query)
        self.assertEqual(yandex_query["rtext"], [f"~{expected_address}"])
        self.assertEqual(yandex_query["rtt"], ["auto"])

    def test_uses_coordinates_only_when_address_is_missing(self):
        links = build_navigation_links(
            {
                "latitude": 58.601654,
                "longitude": 49.614905,
            }
        )
        self.assertEqual(
            urlsplit(links["2ГИС"]).path,
            "/routeSearch/rsType/car/to/49.614905,58.601654",
        )
        self.assertEqual(
            parse_qs(urlsplit(links["Google Maps"]).query)["destination"],
            ["58.601654,49.614905"],
        )
        self.assertEqual(
            parse_qs(urlsplit(links["Яндекс.Навигатор"]).query)["rtext"],
            ["~58.601654,49.614905"],
        )

    def test_returns_no_links_when_address_and_coordinates_are_unavailable(self):
        self.assertEqual(
            build_navigation_links({"latitude": 91, "longitude": 49.6}),
            {},
        )

    def test_returns_no_links_when_order_has_no_destination(self):
        self.assertEqual(build_navigation_links({}), {})


if __name__ == "__main__":
    unittest.main()
