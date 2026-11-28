import os
import re
import tempfile
from pathlib import Path

from dotenv import dotenv_values, set_key

ENV_PATH = Path(__file__).resolve().parent.parent / "Config" / ".env"
APP_ENV_KEYS = (
    "DADATA_API",
    "DADATA_SECRET",
    "TELEGRAM_BOT_TOKEN",
    "FLORIST_TELEGRAM_IDS",
)


def load_app_settings(path: str | Path = ENV_PATH) -> dict[str, str]:
    path = Path(path)
    stored = dotenv_values(path, interpolate=False) if path.exists() else {}
    return {
        key: os.environ.get(key, stored.get(key) or "")
        for key in APP_ENV_KEYS
    }


def normalize_florist_telegram_ids(value: str) -> str:
    ids = [item.strip() for item in value.split(",") if item.strip()]
    if any(
        re.fullmatch(r"[0-9]+", item) is None or int(item) == 0
        for item in ids
    ):
        raise ValueError(
            "ID флористов укажите положительными числами через запятую, "
            "без @ и пробелов внутри."
        )
    return ",".join(dict.fromkeys(str(int(item)) for item in ids))


def save_app_settings(values: dict[str, str], path: str | Path = ENV_PATH) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if any(not isinstance(values.get(key), str) for key in APP_ENV_KEYS):
        raise ValueError("Не все настройки приложения указаны текстом.")
    if any(
        character in values[key]
        for key in APP_ENV_KEYS
        for character in ("\r", "\n", "\0")
    ):
        raise ValueError("Настройки не должны содержать переводы строк.")

    original = path.read_text(encoding="utf-8") if path.exists() else ""
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".env-",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_file.write(original)
            temporary_path = Path(temporary_file.name)

        for key in APP_ENV_KEYS:
            success, _, _ = set_key(
                temporary_path,
                key,
                values[key],
                quote_mode="always",
            )
            if not success:
                raise OSError(f"Не удалось сохранить параметр {key}.")

        temporary_path.chmod(0o600)
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()
