import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from dotenv import dotenv_values

from app import App
from Module.app_settings import (
    APP_ENV_KEYS,
    load_app_settings,
    normalize_florist_telegram_ids,
    save_app_settings,
)


class AppSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.env_path = Path(self.temp_dir.name) / ".env"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_save_updates_known_values_preserves_other_entries_and_restricts_mode(self):
        self.env_path.write_text(
            "# keep this comment\nOTHER_SETTING=untouched\nDADATA_API=old\n",
            encoding="utf-8",
        )
        values = {key: f"new-{key}" for key in APP_ENV_KEYS}

        save_app_settings(values, self.env_path)

        saved = dotenv_values(self.env_path, interpolate=False)
        self.assertEqual(saved["OTHER_SETTING"], "untouched")
        for key in APP_ENV_KEYS:
            self.assertEqual(saved[key], values[key])
        self.assertEqual(self.env_path.stat().st_mode & 0o777, 0o600)

    def test_loading_prefers_active_environment_values(self):
        self.env_path.write_text("DADATA_API=file-token\n", encoding="utf-8")
        with patch.dict(os.environ, {"DADATA_API": "active-token"}):
            settings = load_app_settings(self.env_path)

        self.assertEqual(settings["DADATA_API"], "active-token")

    def test_florist_ids_are_validated_and_deduplicated(self):
        self.assertEqual(
            normalize_florist_telegram_ids("123, 456,123"),
            "123,456",
        )
        self.assertEqual(normalize_florist_telegram_ids("00123,123"), "123")
        self.assertEqual(normalize_florist_telegram_ids(" , "), "")
        with self.assertRaisesRegex(ValueError, "положительными"):
            normalize_florist_telegram_ids("123,@florist")

    def test_multiline_settings_are_rejected_without_writing(self):
        values = {key: "valid" for key in APP_ENV_KEYS}
        values["DADATA_API"] = "line1\nline2"

        with self.assertRaisesRegex(ValueError, "переводы строк"):
            save_app_settings(values, self.env_path)

        self.assertFalse(self.env_path.exists())

    def test_saving_florist_ids_applies_to_running_bot_without_restart(self):
        values = {
            "DADATA_API": "dadata-api",
            "DADATA_SECRET": "dadata-secret",
            "TELEGRAM_BOT_TOKEN": "same-token",
            "FLORIST_TELEGRAM_IDS": "123,456",
        }
        app = App.__new__(App)
        app.settings_entries = {key: Mock() for key in APP_ENV_KEYS}
        for key in APP_ENV_KEYS:
            app.settings_entries[key].get.return_value = values[key]
        app.active_telegram_token = "same-token"
        app.telegram_bot = Mock()
        app.telegram_bot.florist_telegram_ids = {"123"}
        app.telegram_thread = Mock()
        app.telegram_thread.is_alive.return_value = True
        app.settings_status_label = Mock()
        app.settings_save_button = Mock()
        app._restart_telegram_bot = Mock()
        app._run_background_task = Mock(
            side_effect=lambda task, on_success, _on_error: on_success(task())
        )

        with patch("app.save_app_settings") as save_settings, patch.dict(
            os.environ,
            {key: "" for key in APP_ENV_KEYS},
        ):
            App._save_settings(app)

        save_settings.assert_called_once()
        app.telegram_bot.set_florist_telegram_ids.assert_called_once_with(
            {"123", "456"}
        )
        app._restart_telegram_bot.assert_not_called()

    def test_changing_bot_token_restarts_polling_without_restarting_app(self):
        values = {
            "DADATA_API": "",
            "DADATA_SECRET": "",
            "TELEGRAM_BOT_TOKEN": "new-token",
            "FLORIST_TELEGRAM_IDS": "",
        }
        app = App.__new__(App)
        app.settings_entries = {key: Mock() for key in APP_ENV_KEYS}
        for key in APP_ENV_KEYS:
            app.settings_entries[key].get.return_value = values[key]
        app.active_telegram_token = "old-token"
        app.telegram_bot = None
        app.telegram_thread = None
        app.settings_status_label = Mock()
        app.settings_save_button = Mock()
        app._restart_telegram_bot = Mock()
        app._run_background_task = Mock(
            side_effect=lambda task, on_success, _on_error: on_success(task())
        )
        with patch("app.save_app_settings"), patch.dict(
            os.environ,
            {key: "" for key in APP_ENV_KEYS},
        ):
            App._save_settings(app)

        self.assertEqual(app.active_telegram_token, "new-token")
        app._restart_telegram_bot.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
