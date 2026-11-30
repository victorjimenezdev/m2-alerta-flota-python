"""Notification adapters for console, Gmail SMTP and Gmail API."""

from base64 import urlsafe_b64encode
from dataclasses import dataclass, field
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
import json
import smtplib
import ssl
from typing import Protocol
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .config import ConfigError, MailMode, Settings
from .domain import FleetEvent

GMAIL_API_SEND_URL = (
    "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
)


class DeliveryError(RuntimeError):
    """Raised when a mail provider rejects or fails delivery."""

    def __init__(
        self,
        reason: str,
        *,
        retryable: bool = True,
        stage: str = "",
        smtp_code: int | None = None,
    ) -> None:
        """Store a safe error code, stage and retryability flag."""
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable
        self.stage = stage
        self.smtp_code = smtp_code


class AlertNotifier(Protocol):
    """Outbound port for delivering emergency email notifications."""

    mode: MailMode

    def send(
        self,
        event_id: str,
        event: FleetEvent,
        received_at: str,
    ) -> None:
        """Send an emergency notification or raise DeliveryError."""


def build_emergency_email(
    sender: Address,
    recipient: Address,
    event_id: str,
    event: FleetEvent,
    received_at: str,
) -> EmailMessage:
    """Build the RFC-5322 emergency email message for a fleet alert."""
    message = EmailMessage(policy=policy.SMTP)
    message["Subject"] = (
        f"Fleet Emergency Alert - {event.vehicle_plate} (#{event_id})"
    )
    message["From"] = sender
    message["To"] = recipient
    message.set_content(
        "Emergency alert detected in fleet telemetry.\n"
        "\n"
        f"Event ID: {event_id}\n"
        f"Event Type: {event.event_type.value}\n"
        f"Vehicle Plate: {event.vehicle_plate}\n"
        f"Status: {event.status}\n"
        f"Latitude: {event.coordinates.latitude}\n"
        f"Longitude: {event.coordinates.longitude}\n"
        f"Received At (UTC): {received_at}\n"
    )
    return message


@dataclass(frozen=True, slots=True)
class ConsoleNotifier:
    """No-op notifier used for local load tests without credentials."""

    mode: MailMode = MailMode.CONSOLE

    def send(
        self,
        event_id: str,
        event: FleetEvent,
        received_at: str,
    ) -> None:
        """Accept the alert immediately in simulation mode."""


@dataclass(frozen=True, slots=True)
class SmtpGmailNotifier:
    """Deliver emergency alerts through Gmail SMTP over TLS."""

    sender: Address
    recipient: Address
    host: str
    port: int
    use_ssl: bool
    user: str
    password: str = field(repr=False)
    timeout_seconds: float = 8.0
    mode: MailMode = MailMode.SMTP

    def send(
        self,
        event_id: str,
        event: FleetEvent,
        received_at: str,
    ) -> None:
        """Send the MIME message over SSL (465) or STARTTLS (587)."""
        message = build_emergency_email(
            self.sender, self.recipient, event_id, event, received_at
        )
        tls_context = ssl.create_default_context()
        stage = "connect"
        try:
            if self.use_ssl:
                with smtplib.SMTP_SSL(
                    self.host,
                    self.port,
                    timeout=self.timeout_seconds,
                    context=tls_context,
                ) as client:
                    stage = "login"
                    client.login(self.user, self.password)
                    stage = "send_message"
                    client.send_message(message)
                return

            with smtplib.SMTP(
                self.host,
                self.port,
                timeout=self.timeout_seconds,
            ) as client:
                stage = "starttls"
                client.ehlo()
                client.starttls(context=tls_context)
                client.ehlo()
                stage = "login"
                client.login(self.user, self.password)
                stage = "send_message"
                client.send_message(message)
        except smtplib.SMTPAuthenticationError as error:
            raise DeliveryError(
                "SMTPAuthenticationError",
                retryable=False,
                stage=stage,
                smtp_code=error.smtp_code,
            ) from error
        except smtplib.SMTPResponseException as error:
            raise DeliveryError(
                type(error).__name__,
                retryable=error.smtp_code >= 400 and error.smtp_code < 500,
                stage=stage,
                smtp_code=error.smtp_code,
            ) from error
        except (smtplib.SMTPException, OSError) as error:
            raise DeliveryError(
                type(error).__name__,
                retryable=True,
                stage=stage,
            ) from error


@dataclass(frozen=True, slots=True)
class GmailApiNotifier:
    """Deliver emergency alerts through the Gmail REST API."""

    sender: Address
    recipient: Address
    access_token: str = field(repr=False)
    timeout_seconds: float = 8.0
    mode: MailMode = MailMode.GMAIL_API

    def send(
        self,
        event_id: str,
        event: FleetEvent,
        received_at: str,
    ) -> None:
        """Encode the MIME message and POST it to the Gmail REST API."""
        message = build_emergency_email(
            self.sender, self.recipient, event_id, event, received_at
        )
        raw = (
            urlsafe_b64encode(message.as_bytes()).rstrip(b"=").decode("ascii")
        )
        request = Request(
            GMAIL_API_SEND_URL,
            data=json.dumps({"raw": raw}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.access_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds):
                return
        except HTTPError as error:
            retryable = error.code >= 500 or error.code == 429
            raise DeliveryError(
                f"HTTP_{error.code}", retryable=retryable
            ) from error
        except OSError as error:
            raise DeliveryError(
                type(error).__name__, retryable=True
            ) from error


def create_notifier(settings: Settings) -> AlertNotifier:
    """Create the configured alert notifier adapter from Settings."""
    if settings.mail_mode is MailMode.CONSOLE:
        return ConsoleNotifier()
    if settings.alert_from is None or settings.alert_to is None:
        raise ConfigError("Sender and recipient email addresses are required")
    if settings.mail_mode is MailMode.SMTP:
        return SmtpGmailNotifier(
            sender=settings.alert_from,
            recipient=settings.alert_to,
            host=settings.smtp_host,
            port=settings.smtp_port,
            use_ssl=settings.smtp_use_ssl,
            user=settings.smtp_user,
            password=settings.smtp_password,
            timeout_seconds=settings.smtp_timeout_seconds,
        )
    return GmailApiNotifier(
        sender=settings.alert_from,
        recipient=settings.alert_to,
        access_token=settings.gmail_access_token,
        timeout_seconds=settings.smtp_timeout_seconds,
    )
