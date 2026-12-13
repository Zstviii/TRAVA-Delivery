import base64
import binascii
import hashlib
import hmac
import secrets

from argon2.low_level import Type, hash_secret_raw
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


ENCRYPTED_VALUE_PREFIX = "enc:v1:"
LOOKUP_VALUE_PREFIX = "hmac:v1:"
SALT_SIZE = 16
ARGON2_MEMORY_KIB = 64 * 1024
ARGON2_TIME_COST = 3
ARGON2_PARALLELISM = 2
DERIVED_KEY_SIZE = 64
ENCRYPTION_KEY_SIZE = 32


class DataProtectionError(RuntimeError):
    pass


class InvalidPassphraseError(DataProtectionError):
    pass


class PersonalDataCipher:
    def __init__(self, passphrase: str, salt: bytes):
        if not passphrase:
            raise ValueError("Мастер-пароль не может быть пустым.")
        if len(salt) != SALT_SIZE:
            raise DataProtectionError("Повреждены параметры защиты базы данных.")

        key_material = hash_secret_raw(
            secret=passphrase.encode("utf-8"),
            salt=salt,
            time_cost=ARGON2_TIME_COST,
            memory_cost=ARGON2_MEMORY_KIB,
            parallelism=ARGON2_PARALLELISM,
            hash_len=DERIVED_KEY_SIZE,
            type=Type.ID,
        )
        self._aead = AESGCM(key_material[:ENCRYPTION_KEY_SIZE])
        self._lookup_key = key_material[ENCRYPTION_KEY_SIZE:]

    @staticmethod
    def new_salt() -> bytes:
        return secrets.token_bytes(SALT_SIZE)

    def encrypt(self, context: str, value: object) -> str | None:
        if value is None:
            return None
        nonce = secrets.token_bytes(12)
        ciphertext = self._aead.encrypt(
            nonce,
            str(value).encode("utf-8"),
            context.encode("utf-8"),
        )
        encoded = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")
        return f"{ENCRYPTED_VALUE_PREFIX}{encoded}"

    def decrypt(self, context: str, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value.startswith(
            ENCRYPTED_VALUE_PREFIX
        ):
            raise DataProtectionError(
                f"Персональные данные в поле {context} не зашифрованы."
            )
        try:
            encrypted = base64.urlsafe_b64decode(
                value[len(ENCRYPTED_VALUE_PREFIX) :].encode("ascii")
            )
            if len(encrypted) < 12 + 16:
                raise ValueError("Encrypted value is too short.")
            plaintext = self._aead.decrypt(
                encrypted[:12],
                encrypted[12:],
                context.encode("utf-8"),
            )
            return plaintext.decode("utf-8")
        except (InvalidTag, UnicodeDecodeError, ValueError, binascii.Error) as error:
            raise DataProtectionError(
                f"Не удалось расшифровать поле {context}. "
                "Проверьте мастер-пароль и целостность базы."
            ) from error

    def lookup(self, context: str, value: object) -> str | None:
        if value is None:
            return None
        message = context.encode("utf-8") + b"\0" + str(value).encode("utf-8")
        digest = hmac.new(self._lookup_key, message, hashlib.sha256).hexdigest()
        return f"{LOOKUP_VALUE_PREFIX}{digest}"

    def make_verifier(self) -> str:
        return self.encrypt("data-protection.verifier", "trava-database-v1")

    def verify(self, verifier: str) -> None:
        try:
            valid = hmac.compare_digest(
                self.decrypt("data-protection.verifier", verifier) or "",
                "trava-database-v1",
            )
        except DataProtectionError as error:
            raise InvalidPassphraseError(
                "Не удалось открыть базу: мастер-пароль неверен "
                "или данные повреждены."
            ) from error
        if not valid:
            raise InvalidPassphraseError(
                "Не удалось открыть базу: мастер-пароль неверен "
                "или данные повреждены."
            )


class PlaintextDataCipher:
    """Compatibility cipher for an explicitly unencrypted local deployment.

    It keeps the storage interface stable while making the security choice
    explicit at database open time. Existing encrypted databases still require
    ``PersonalDataCipher`` and can never be silently opened in this mode.
    """

    @staticmethod
    def encrypt(context: str, value: object) -> str | None:
        del context
        return None if value is None else str(value)

    @staticmethod
    def decrypt(context: str, value: object) -> str | None:
        del context
        return None if value is None else str(value)

    @staticmethod
    def lookup(context: str, value: object) -> str | None:
        if value is None:
            return None
        digest = hashlib.sha256(
            context.encode("utf-8") + b"\0" + str(value).encode("utf-8")
        ).hexdigest()
        return f"plain:v1:{digest}"
