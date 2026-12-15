"""Core application service for fleet event ingestion and alerting."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import logging
import time
from uuid import uuid4

from .config import MailMode
from .domain import EventType, FleetEvent, parse_event, utc_now
from .logging_utils import log_event
from .notifier import AlertNotifier, DeliveryError
from .queue_publisher import AlertQueuePublisher

LOGGER = logging.getLogger(__name__)
TRANSIENT_RETRY_DELAY_SECONDS = 0.5
EMAIL_PARALLEL_WORKERS = 5


@dataclass(frozen=True, slots=True)
class EventResult:
    """Outcome returned after processing a single fleet event."""

    event_id: str
    event_type: EventType
    received_at: str
    alert_delivery: str
    alert_sent_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Serialize the processing outcome as a JSON dictionary."""
        result: dict[str, object] = {
            "event_id": self.event_id,
            "type": self.event_type.value,
            "received_at": self.received_at,
            "alert_delivery": self.alert_delivery,
        }
        if self.alert_sent_at is not None:
            result["alert_sent_at"] = self.alert_sent_at
        return result


class FleetAlertService:
    """Coordinate validation, logging and emergency notification."""

    def __init__(
        self,
        notifier: AlertNotifier,
        *,
        queue_publisher: AlertQueuePublisher | None = None,
        retry_delay_seconds: float = TRANSIENT_RETRY_DELAY_SECONDS,
    ) -> None:
        """Inject outbound notification and optional queue adapters."""
        self.notifier = notifier
        self.queue_publisher = queue_publisher
        self.retry_delay_seconds = retry_delay_seconds

    def process_event(
        self,
        payload: object,
        *,
        event_id: str | None = None,
    ) -> EventResult:
        """Validate an event and trigger delivery for emergencies."""
        received_at = utc_now()
        event = parse_event(payload)
        resolved_id = event_id or uuid4().hex[:12]

        if not event.is_emergency:
            return EventResult(
                event_id=resolved_id,
                event_type=event.event_type,
                received_at=received_at,
                alert_delivery="not_required",
            )

        log_event(
            LOGGER,
            logging.INFO,
            "emergency_received",
            event_id=resolved_id,
            received_at=received_at,
            vehicle_plate=event.vehicle_plate,
            status=event.status,
            latitude=event.coordinates.latitude,
            longitude=event.coordinates.longitude,
        )

        if self.queue_publisher is not None:
            message_id = self.queue_publisher.publish(
                resolved_id, event, received_at
            )
            log_event(
                LOGGER,
                logging.INFO,
                "emergency_queued",
                event_id=resolved_id,
                message_id=message_id,
                queued_at=utc_now(),
            )
            return EventResult(
                event_id=resolved_id,
                event_type=event.event_type,
                received_at=received_at,
                alert_delivery="queued",
            )

        sent_at = self._deliver_alert(resolved_id, event, received_at)
        delivery = (
            "simulated" if self.notifier.mode is MailMode.CONSOLE else "sent"
        )
        return EventResult(
            event_id=resolved_id,
            event_type=event.event_type,
            received_at=received_at,
            alert_delivery=delivery,
            alert_sent_at=sent_at,
        )

    def deliver_queued_emergency(
        self,
        event_id: str,
        payload: object,
        received_at: str,
    ) -> str:
        """Deliver an emergency alert consumed from an SQS record."""
        event = parse_event(payload)
        return self._deliver_alert(event_id, event, received_at)

    def deliver_queued_batch(
        self,
        batch: list[tuple[str, str, object, str]],
    ) -> list[str]:
        """Deliver alerts concurrently and return failed SQS IDs."""
        if not batch:
            return []
        started = time.monotonic()
        failures = []
        with ThreadPoolExecutor(max_workers=EMAIL_PARALLEL_WORKERS) as pool:
            futures = {
                pool.submit(
                    self.deliver_queued_emergency, event_id, payload, received
                ): message_id
                for event_id, message_id, payload, received in batch
            }
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as error:
                    message_id = futures[future]
                    failures.append(message_id)
                    log_event(
                        LOGGER,
                        logging.ERROR,
                        "sqs_record_failed",
                        message_id=message_id,
                        reason=type(error).__name__,
                    )
        log_event(
            LOGGER,
            logging.INFO,
            "alert_batch_completed",
            batch_size=len(batch),
            failed_count=len(failures),
            mode=self.notifier.mode.value,
            delivery_ms=round((time.monotonic() - started) * 1000, 1),
        )
        return failures

    def _deliver_alert(
        self,
        event_id: str,
        event: FleetEvent,
        received_at: str,
    ) -> str:
        started = time.monotonic()
        try:
            self.notifier.send(event_id, event, received_at)
        except DeliveryError as first_error:
            if not first_error.retryable:
                log_event(
                    LOGGER,
                    logging.ERROR,
                    "alert_delivery_failed",
                    event_id=event_id,
                    mode=self.notifier.mode.value,
                    reason=first_error.reason,
                    stage=first_error.stage,
                    smtp_code=first_error.smtp_code,
                    retryable=False,
                )
                raise
            log_event(
                LOGGER,
                logging.WARNING,
                "alert_delivery_retrying",
                event_id=event_id,
                mode=self.notifier.mode.value,
                reason=first_error.reason,
                stage=first_error.stage,
                smtp_code=first_error.smtp_code,
            )
            if self.retry_delay_seconds > 0:
                time.sleep(self.retry_delay_seconds)
            try:
                self.notifier.send(event_id, event, received_at)
            except DeliveryError as second_error:
                log_event(
                    LOGGER,
                    logging.ERROR,
                    "alert_delivery_failed",
                    event_id=event_id,
                    mode=self.notifier.mode.value,
                    reason=second_error.reason,
                    stage=second_error.stage,
                    smtp_code=second_error.smtp_code,
                    retryable=second_error.retryable,
                )
                raise

        sent_at = utc_now()
        elapsed_ms = round((time.monotonic() - started) * 1000, 1)
        event_name = (
            "alert_simulated"
            if self.notifier.mode is MailMode.CONSOLE
            else "alert_sent"
        )
        log_event(
            LOGGER,
            logging.INFO,
            event_name,
            event_id=event_id,
            mode=self.notifier.mode.value,
            received_at=received_at,
            sent_at=sent_at,
            delivery_ms=elapsed_ms,
        )
        return sent_at
