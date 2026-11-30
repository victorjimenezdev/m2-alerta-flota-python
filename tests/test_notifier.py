"""Test email formatting and SMTP / Gmail API notification adapters."""

from base64 import urlsafe_b64decode
from email import policy
from email.headerregistry import Address
from email.parser import BytesParser
import json
import smtplib
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from fleet_alerts.domain import parse_event
from fleet_alerts.notifier import (
    DeliveryError,
    GmailApiNotifier,
    SmtpGmailNotifier,
    build_emergency_email,
)


class NotifierTests(unittest.TestCase):
    """Verify MIME output, SMTP TLS paths and error classification."""

    def setUp(self) -> None:
        self.sender = Address(addr_spec="sender@example.com")
        self.recipient = Address(addr_spec="recipient@example.com")
        self.received_at = "2026-12-01T12:00:00.000+00:00"
        self.event = parse_event(
            {
                "type": "Emergency",
                "vehicle_plate": "VFH-600",
                "status": "OK",
                "coordinates": {
                    "latitude": "3.450000",
                    "longitude": "-76.530000",
                },
            }
        )

    def test_emergency_email_includes_plate_coordinates_and_timestamp(self):
        message = build_emergency_email(
            self.sender,
            self.recipient,
            "evt-42",
            self.event,
            self.received_at,
        )
        body = message.get_content()
        self.assertIn("VFH-600", message["Subject"])
        self.assertIn("#evt-42", message["Subject"])
        self.assertIn("Event Type: Emergency", body)
        self.assertIn("Vehicle Plate: VFH-600", body)
        self.assertIn("Latitude: 3.45", body)
        self.assertIn("Longitude: -76.53", body)
        self.assertIn(self.received_at, body)

    @patch("fleet_alerts.notifier.smtplib.SMTP_SSL")
    def test_smtp_ssl_logs_in_and_sends_message(self, smtp_ssl_cls):
        client = MagicMock()
        smtp_ssl_cls.return_value.__enter__.return_value = client
        notifier = SmtpGmailNotifier(
            sender=self.sender,
            recipient=self.recipient,
            host="smtp.gmail.com",
            port=465,
            use_ssl=True,
            user="sender@example.com",
            password="test-password",
        )
        notifier.send("evt-1", self.event, self.received_at)

        smtp_ssl_cls.assert_called_once()
        client.login.assert_called_once_with(
            "sender@example.com", "test-password"
        )
        client.send_message.assert_called_once()
        self.assertNotIn("test-password", repr(notifier))

    @patch("fleet_alerts.notifier.smtplib.SMTP")
    def test_smtp_starttls_upgrades_connection_before_login(self, smtp_cls):
        client = MagicMock()
        smtp_cls.return_value.__enter__.return_value = client
        notifier = SmtpGmailNotifier(
            sender=self.sender,
            recipient=self.recipient,
            host="smtp.gmail.com",
            port=587,
            use_ssl=False,
            user="sender@example.com",
            password="test-password",
        )
        notifier.send("evt-2", self.event, self.received_at)

        client.starttls.assert_called_once()
        client.login.assert_called_once_with(
            "sender@example.com", "test-password"
        )
        client.send_message.assert_called_once()

    @patch("fleet_alerts.notifier.smtplib.SMTP_SSL")
    def test_smtp_auth_error_is_non_retryable(self, smtp_ssl_cls):
        client = MagicMock()
        client.login.side_effect = smtplib.SMTPAuthenticationError(
            535, b"Username and Password not accepted"
        )
        smtp_ssl_cls.return_value.__enter__.return_value = client
        notifier = SmtpGmailNotifier(
            sender=self.sender,
            recipient=self.recipient,
            host="smtp.gmail.com",
            port=465,
            use_ssl=True,
            user="sender@example.com",
            password="bad-password",
        )
        with self.assertRaises(DeliveryError) as ctx:
            notifier.send("evt-3", self.event, self.received_at)
        self.assertEqual(ctx.exception.reason, "SMTPAuthenticationError")
        self.assertFalse(ctx.exception.retryable)

    @patch("fleet_alerts.notifier.urlopen")
    def test_gmail_api_encodes_mime_and_classifies_http_errors(self, open_url):
        notifier = GmailApiNotifier(
            sender=self.sender,
            recipient=self.recipient,
            access_token="mock-token",
        )
        notifier.send("7", self.event, self.received_at)

        request = open_url.call_args.args[0]
        raw = json.loads(request.data)["raw"]
        decoded = BytesParser(policy=policy.default).parsebytes(
            urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        )
        self.assertEqual(decoded["To"], str(self.recipient))
        self.assertIn("VFH-600", decoded.get_content())

        http_error = HTTPError(request.full_url, 401, "Unauthorized", {}, None)
        self.addCleanup(http_error.close)
        open_url.side_effect = http_error
        with self.assertRaises(DeliveryError) as ctx:
            notifier.send("8", self.event, self.received_at)
        self.assertFalse(ctx.exception.retryable)


if __name__ == "__main__":
    unittest.main()
