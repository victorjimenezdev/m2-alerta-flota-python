"""Test .env file loading, env precedence and secret masking."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fleet_alerts.config import (
    ConfigError,
    MailMode,
    Settings,
    load_dotenv,
    parse_dotenv_lines,
)


class ConfigTests(unittest.TestCase):
    """Verify stdlib .env loading and runtime Settings validation."""

    def test_parse_dotenv_handles_quotes_exports_and_comments(self):
        parsed = parse_dotenv_lines(
            [
                "# full-line comment",
                "MAIL_MODE=smtp  # inline comment",
                'export SMTP_USER="alerts@example.com"',
                "SMTP_PASSWORD='p@ss#word**'",
                "PORT=9000",
                "INVALID LINE WITHOUT EQUALS",
                "123BAD=skip",
            ]
        )
        self.assertEqual(
            parsed,
            {
                "MAIL_MODE": "smtp",
                "SMTP_USER": "alerts@example.com",
                "SMTP_PASSWORD": "p@ss#word**",
                "PORT": "9000",
            },
        )

    def test_os_environment_wins_over_dotenv_file(self):
        with TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "MAIL_MODE=smtp\n"
                "SMTP_USER=file@example.com\n"
                "SMTP_PASSWORD=file-secret\n"
                "ALERT_TO=file@example.com\n",
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {"ALERT_TO": "override@example.com"},
                clear=True,
            ):
                loaded = load_dotenv(env_file)
                self.assertEqual(loaded, env_file)
                settings = Settings.from_environment(load_env_file=False)

        self.assertIs(settings.mail_mode, MailMode.SMTP)
        self.assertEqual(str(settings.alert_from), "file@example.com")
        self.assertEqual(str(settings.alert_to), "override@example.com")
        self.assertNotIn("file-secret", repr(settings))

    def test_smtp_port_587_defaults_to_starttls(self):
        settings = Settings.from_environment(
            {
                "MAIL_MODE": "smtp",
                "SMTP_PORT": "587",
                "SMTP_USER": "sender@example.com",
                "SMTP_PASSWORD": "app-password",
                "ALERT_TO": "dest@example.com",
            }
        )
        self.assertEqual(settings.smtp_port, 587)
        self.assertFalse(settings.smtp_use_ssl)

    def test_invalid_mode_and_missing_smtp_credentials_raise(self):
        with self.assertRaises(ConfigError):
            Settings.from_environment({"MAIL_MODE": "carrier-pigeon"})
        with self.assertRaises(ConfigError):
            Settings.from_environment(
                {"MAIL_MODE": "smtp", "SMTP_USER": "sender@example.com"}
            )
        with self.assertRaises(ConfigError):
            Settings.from_environment(
                {
                    "MAIL_MODE": "gmail",
                    "GMAIL_FROM": "sender@example.com",
                    "ALERT_TO": "dest@example.com",
                }
            )


if __name__ == "__main__":
    unittest.main()
