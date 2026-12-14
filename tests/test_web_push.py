import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from requests.exceptions import ConnectionError

from Module.web_push import (
    VapidConfig,
    load_vapid_config,
    send_web_push,
    validate_push_subscription,
)


def _encoded(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _subscription(endpoint: str = "https://fcm.googleapis.com/send/test"):
    return {
        "endpoint": endpoint,
        "keys": {
            "p256dh": _encoded(b"\x04" + bytes(range(1, 65))),
            "auth": _encoded(bytes(range(16))),
        },
    }


class WebPushTests(unittest.TestCase):
    def test_push_subscription_accepts_supported_public_provider(self):
        subscription = validate_push_subscription(_subscription())

        self.assertEqual(subscription["endpoint"], _subscription()["endpoint"])
        self.assertEqual(len(subscription["p256dh"]), 87)
        self.assertEqual(len(subscription["auth"]), 22)

    def test_push_subscription_rejects_non_https_and_private_endpoints(self):
        for endpoint in (
            "http://fcm.googleapis.com/send/test",
            "https://127.0.0.1/push",
            "https://attacker.example/push",
        ):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(ValueError):
                    validate_push_subscription(_subscription(endpoint))

    def test_vapid_config_derives_browser_public_key_from_private_pem(self):
        private_key = ec.generate_private_key(ec.SECP256R1())
        pem = private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            key_path = Path(temp_dir) / "vapid.pem"
            key_path.write_bytes(pem)
            key_path.chmod(0o600)
            with patch.dict(
                os.environ,
                {
                    "TRAVA_VAPID_PRIVATE_KEY_FILE": str(key_path),
                    "TRAVA_VAPID_SUBJECT": "mailto:admin@example.invalid",
                },
                clear=False,
            ):
                config = load_vapid_config()

        self.assertIsNotNone(config)
        self.assertEqual(config.private_key_path, key_path.resolve())
        self.assertEqual(len(config.public_key), 87)

    def test_webpush_passes_subscription_payload_and_timeout(self):
        config = VapidConfig(
            private_key_path=Path("/not-read-by-mock.pem"),
            subject="mailto:admin@example.invalid",
            public_key="public-key",
        )
        subscription = validate_push_subscription(_subscription())

        with patch("Module.web_push.webpush") as webpush:
            send_web_push(
                subscription,
                {"title": "Назначен заказ", "body": "Есть новый заказ."},
                config,
            )

        self.assertEqual(webpush.call_args.kwargs["timeout"], 5)
        self.assertEqual(webpush.call_args.kwargs["headers"], {"Urgency": "high"})
        self.assertEqual(
            webpush.call_args.kwargs["subscription_info"]["endpoint"],
            subscription["endpoint"],
        )

    def test_webpush_retries_once_after_transient_network_failure(self):
        config = VapidConfig(
            private_key_path=Path("/not-read-by-mock.pem"),
            subject="mailto:admin@example.invalid",
            public_key="public-key",
        )
        subscription = validate_push_subscription(_subscription())

        with (
            patch(
                "Module.web_push.webpush",
                side_effect=[ConnectionError("temporary network failure"), None],
            ) as webpush,
            patch("Module.web_push.time.sleep") as sleep,
        ):
            send_web_push(subscription, {"title": "Test"}, config)

        self.assertEqual(webpush.call_count, 2)
        sleep.assert_called_once_with(0.25)
