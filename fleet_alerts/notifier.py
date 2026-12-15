"""Notification adapters for console, Gmail SMTP and Gmail API."""

from base64 import urlsafe_b64encode
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
import json
import logging
import random
import smtplib
import ssl
import time
from typing import Protocol
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .config import ConfigError, MailMode, Settings
from .domain import FleetEvent
from .logging_utils import log_event

LOGGER = logging.getLogger(__name__)

GMAIL_API_SEND_URL = (
    "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
)
SMTP_RETRYABLE_STAGES = frozenset({"connect", "starttls", "login"})
SMTP_MAX_ATTEMPTS = 3
SMTP_BACKOFF_BASE_SECONDS = 0.5
SMTP_BACKOFF_MAX_SECONDS = 2.0
SMTP_BACKOFF_JITTER_RATIO = 0.2
CIRCUIT_BREAKER_THRESHOLD = 3
CIRCUIT_BREAKER_TIMEOUT_SECONDS = 60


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

    def send_batch(
        self,
        batch: list[tuple[str, FleetEvent, str]],
    ) -> None:
        """Send multiple emergency notifications."""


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

    def send_batch(
        self,
        batch: list[tuple[str, FleetEvent, str]],
    ) -> None:
        """Accept batch immediately in simulation mode."""


@dataclass(slots=True)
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
    _login_failures: int = field(default=0, init=False, repr=False)
    _circuit_open_at: datetime | None = field(
        default=None, init=False, repr=False
    )

    def health_check(self) -> None:
        """Validate SMTP credentials by attempting a login."""
        tls_context = ssl.create_default_context()
        stage = "health_check"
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
            else:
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
            log_event(
                LOGGER,
                logging.INFO,
                "smtp_health_check_passed",
                host=self.host,
                port=self.port,
            )
        except (smtplib.SMTPException, OSError) as error:
            raise DeliveryError(
                f"SMTP health check failed: {type(error).__name__}",
                retryable=False,
                stage=stage,
            ) from error

    def _is_circuit_open(self) -> bool:
        circuit_open_at = self._circuit_open_at
        if circuit_open_at is None:
            return False
        elapsed = (datetime.now(UTC) - circuit_open_at).total_seconds()
        if elapsed > CIRCUIT_BREAKER_TIMEOUT_SECONDS:
            self._circuit_open_at = None
            self._login_failures = 0
            log_event(
                LOGGER,
                logging.INFO,
                "circuit_breaker_recovered",
                host=self.host,
                port=self.port,
            )
            return False
        return True

    def _record_login_failure(self) -> None:
        self._login_failures += 1
        if self._login_failures >= CIRCUIT_BREAKER_THRESHOLD:
            self._circuit_open_at = datetime.now(UTC)
            log_event(
                LOGGER,
                logging.ERROR,
                "circuit_breaker_opened",
                host=self.host,
                port=self.port,
                failure_count=self._login_failures,
                timeout_seconds=CIRCUIT_BREAKER_TIMEOUT_SECONDS,
            )

    def _reset_login_failures(self) -> None:
        self._login_failures = 0
        self._circuit_open_at = None

    def send(
        self,
        event_id: str,
        event: FleetEvent,
        received_at: str,
    ) -> None:
        """Send one message with the configured connection timeout."""
        if self._is_circuit_open():
            raise DeliveryError("SMTP circuit open", stage="circuit_breaker")
        tls_context = ssl.create_default_context()
        for attempt in range(1, SMTP_MAX_ATTEMPTS + 1):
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
                        message = build_emergency_email(
                            self.sender,
                            self.recipient,
                            event_id,
                            event,
                            received_at,
                        )
                        client.send_message(message)
                    self._reset_login_failures()
                    log_event(
                        LOGGER,
                        logging.INFO,
                        "smtp_message_accepted",
                        event_id=event_id,
                        mode="smtp",
                    )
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
                    message = build_emergency_email(
                        self.sender,
                        self.recipient,
                        event_id,
                        event,
                        received_at,
                    )
                    client.send_message(message)
                self._reset_login_failures()
                log_event(
                    LOGGER,
                    logging.INFO,
                    "smtp_message_accepted",
                    event_id=event_id,
                    mode="smtp",
                )
                return
            except smtplib.SMTPAuthenticationError as error:
                self._record_login_failure()
                raise DeliveryError(
                    "SMTPAuthenticationError",
                    retryable=False,
                    stage=stage,
                    smtp_code=error.smtp_code,
                ) from error
            except smtplib.SMTPResponseException as error:
                if stage == "login":
                    self._record_login_failure()
                retryable = 400 <= error.smtp_code < 500
                can_retry = (
                    retryable
                    and stage in SMTP_RETRYABLE_STAGES
                    and attempt < SMTP_MAX_ATTEMPTS
                )
                if can_retry:
                    self._sleep_before_retry(
                        reason=type(error).__name__,
                        stage=stage,
                        attempt=attempt,
                    )
                    continue
                raise DeliveryError(
                    type(error).__name__,
                    retryable=retryable,
                    stage=stage,
                    smtp_code=error.smtp_code,
                ) from error
            except (smtplib.SMTPException, OSError) as error:
                if stage == "login":
                    self._record_login_failure()
                can_retry = (
                    stage in SMTP_RETRYABLE_STAGES
                    and attempt < SMTP_MAX_ATTEMPTS
                )
                if can_retry:
                    self._sleep_before_retry(
                        reason=type(error).__name__,
                        stage=stage,
                        attempt=attempt,
                    )
                    continue
                raise DeliveryError(
                    type(error).__name__,
                    retryable=True,
                    stage=stage,
                ) from error

    def send_batch(
        self,
        batch: list[tuple[str, FleetEvent, str]],
    ) -> None:
        """Send multiple emails over one SMTP connection."""
        if not batch:
            return

        if self._is_circuit_open():
            raise DeliveryError(
                "SMTP circuit breaker is open (too many login failures)",
                retryable=True,
                stage="circuit_breaker",
            )

        tls_context = ssl.create_default_context()
        for attempt in range(1, SMTP_MAX_ATTEMPTS + 1):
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
                        self._send_batch_messages(client, batch)
                    self._reset_login_failures()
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
                    self._send_batch_messages(client, batch)
                self._reset_login_failures()
                return
            except smtplib.SMTPAuthenticationError as error:
                self._record_login_failure()
                raise DeliveryError(
                    "SMTPAuthenticationError",
                    retryable=False,
                    stage=stage,
                    smtp_code=error.smtp_code,
                ) from error
            except smtplib.SMTPResponseException as error:
                if stage == "login":
                    self._record_login_failure()
                retryable = 400 <= error.smtp_code < 500
                can_retry = (
                    retryable
                    and stage in SMTP_RETRYABLE_STAGES
                    and attempt < SMTP_MAX_ATTEMPTS
                )
                if can_retry:
                    self._sleep_before_retry(
                        reason=type(error).__name__,
                        stage=stage,
                        attempt=attempt,
                    )
                    continue
                raise DeliveryError(
                    type(error).__name__,
                    retryable=retryable,
                    stage=stage,
                    smtp_code=error.smtp_code,
                ) from error
            except (smtplib.SMTPException, OSError) as error:
                if stage == "login":
                    self._record_login_failure()
                can_retry = (
                    stage in SMTP_RETRYABLE_STAGES
                    and attempt < SMTP_MAX_ATTEMPTS
                )
                if can_retry:
                    self._sleep_before_retry(
                        reason=type(error).__name__,
                        stage=stage,
                        attempt=attempt,
                    )
                    continue
                raise DeliveryError(
                    type(error).__name__,
                    retryable=True,
                    stage=stage,
                ) from error

    def _send_batch_messages(
        self,
        client: smtplib.SMTP,
        batch: list[tuple[str, FleetEvent, str]],
    ) -> None:
        batch_start = datetime.now(UTC)
        for event_id, event, received_at in batch:
            message = build_emergency_email(
                self.sender,
                self.recipient,
                event_id,
                event,
                received_at,
            )
            client.send_message(message)

        batch_end = datetime.now(UTC)
        batch_duration_ms = round(
            (batch_end - batch_start).total_seconds() * 1000, 1
        )
        log_event(
            LOGGER,
            logging.INFO,
            "emergency_emails_sent",
            batch_size=len(batch),
            total_delivery_ms=batch_duration_ms,
            avg_delivery_ms=round(batch_duration_ms / len(batch), 1),
        )

    def _sleep_before_retry(
        self,
        *,
        reason: str,
        stage: str,
        attempt: int,
    ) -> None:
        backoff_seconds = min(
            SMTP_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)),
            SMTP_BACKOFF_MAX_SECONDS,
        )
        jitter_seconds = random.uniform(
            0.0, backoff_seconds * SMTP_BACKOFF_JITTER_RATIO
        )
        wait_seconds = backoff_seconds + jitter_seconds
        log_event(
            LOGGER,
            logging.WARNING,
            "smtp_batch_retrying",
            reason=reason,
            stage=stage,
            attempt=attempt,
            max_attempts=SMTP_MAX_ATTEMPTS,
            retry_in_seconds=round(wait_seconds, 3),
        )
        time.sleep(wait_seconds)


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
        self.send_batch([(event_id, event, received_at)])

    def send_batch(
        self,
        batch: list[tuple[str, FleetEvent, str]],
    ) -> None:
        """Send emails sequentially via the Gmail API."""
        if not batch:
            return

        for event_id, event, received_at in batch:
            message = build_emergency_email(
                self.sender, self.recipient, event_id, event, received_at
            )
            raw = (
                urlsafe_b64encode(message.as_bytes())
                .rstrip(b"=")
                .decode("ascii")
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
                    pass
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
