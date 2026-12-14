import base64
import binascii
import json
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import WebPushException, webpush
from requests.exceptions import RequestException


_BASE64URL_PATTERN = re.compile(r"[A-Za-z0-9_-]+\Z")
_RETRYABLE_PUSH_STATUSES = {429, 500, 502, 503, 504}
_ALLOWED_PUSH_HOSTS = {
    "fcm.googleapis.com",
    "web.push.apple.com",
}


@dataclass(frozen=True)
class VapidConfig:
    private_key_path: Path
    subject: str
    public_key: str


def _base64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _decode_subscription_key(value: object, expected_size: int) -> str:
    if (
        not isinstance(value, str)
        or not _BASE64URL_PATTERN.fullmatch(value)
    ):
        raise ValueError("Некорректный ключ push-подписки.")
    try:
        decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, binascii.Error) as error:
        raise ValueError("Некорректный ключ push-подписки.") from error
    if len(decoded) != expected_size:
        raise ValueError("Некорректный размер ключа push-подписки.")
    if expected_size == 65 and decoded[0] != 4:
        raise ValueError("Некорректный публичный ключ push-подписки.")
    return value


def validate_push_endpoint(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 2048
    ):
        raise ValueError("Некорректный адрес push-подписки.")
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    allowed_host = (
        host in _ALLOWED_PUSH_HOSTS
        or host.endswith(".push.services.mozilla.com")
        or host.endswith(".notify.windows.com")
    )
    if (
        parsed.scheme != "https"
        or not allowed_host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
    ):
        raise ValueError("Адрес push-сервера не поддерживается.")
    return value


def validate_push_subscription(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("Ожидалась push-подписка браузера.")
    endpoint = validate_push_endpoint(value.get("endpoint"))
    keys = value.get("keys")
    if not isinstance(keys, dict):
        raise ValueError("Некорректная push-подписка браузера.")
    return {
        "endpoint": endpoint,
        "p256dh": _decode_subscription_key(keys.get("p256dh"), 65),
        "auth": _decode_subscription_key(keys.get("auth"), 16),
    }


def load_vapid_config() -> VapidConfig | None:
    private_key_setting = os.environ.get(
        "TRAVA_VAPID_PRIVATE_KEY_FILE", ""
    ).strip()
    subject = os.environ.get("TRAVA_VAPID_SUBJECT", "").strip()
    if not private_key_setting and not subject:
        return None
    if not private_key_setting or not subject:
        raise RuntimeError(
            "Для Web Push задайте TRAVA_VAPID_PRIVATE_KEY_FILE и "
            "TRAVA_VAPID_SUBJECT в Config/.env."
        )
    if not (
        subject.startswith("mailto:")
        or subject.startswith("https://")
    ):
        raise RuntimeError(
            "TRAVA_VAPID_SUBJECT должен быть mailto: или HTTPS URL."
        )

    private_key_path = Path(private_key_setting).expanduser()
    if not private_key_path.is_absolute():
        private_key_path = Path(__file__).resolve().parent.parent / private_key_path
    private_key_path = private_key_path.resolve()
    try:
        if stat.S_IMODE(private_key_path.stat().st_mode) & 0o077:
            raise RuntimeError(
                "VAPID private key доступен группе/другим пользователям; "
                "установите права 0600."
            )
        private_key = serialization.load_pem_private_key(
            private_key_path.read_bytes(),
            password=None,
        )
    except (OSError, ValueError, TypeError) as error:
        raise RuntimeError(
            "Не удалось прочитать VAPID private key. Проверьте путь и формат PEM."
        ) from error
    if (
        not isinstance(private_key, ec.EllipticCurvePrivateKey)
        or not isinstance(private_key.curve, ec.SECP256R1)
    ):
        raise RuntimeError("VAPID private key должен использовать P-256.")

    public_numbers = private_key.public_key().public_numbers()
    public_key = (
        b"\x04"
        + public_numbers.x.to_bytes(32, "big")
        + public_numbers.y.to_bytes(32, "big")
    )
    return VapidConfig(
        private_key_path=private_key_path,
        subject=subject,
        public_key=_base64url_encode(public_key),
    )


def send_web_push(
    subscription: dict[str, object],
    payload: dict[str, object],
    config: VapidConfig,
) -> None:
    for attempt in range(2):
        try:
            webpush(
                subscription_info={
                    "endpoint": subscription["endpoint"],
                    "keys": {
                        "p256dh": subscription["p256dh"],
                        "auth": subscription["auth"],
                    },
                },
                data=json.dumps(payload, ensure_ascii=False),
                vapid_private_key=str(config.private_key_path),
                vapid_claims={"sub": config.subject},
                headers={"Urgency": "high"},
                ttl=3600,
                timeout=5,
            )
            return
        except WebPushException as error:
            status = (
                error.response.status_code
                if error.response is not None
                else None
            )
            if attempt == 1 or status not in _RETRYABLE_PUSH_STATUSES:
                raise
        except RequestException:
            if attempt == 1:
                raise
        time.sleep(0.25)
