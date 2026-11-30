"""Local background worker for delivering persisted SQLite alerts."""

import json
import logging
import sqlite3
from threading import Event

from .config import DEFAULT_RETRY_SECONDS, MailMode
from .domain import parse_event, utc_now
from .logging_utils import log_event
from .notifier import AlertNotifier, DeliveryError
from .store import EventStore

LOGGER = logging.getLogger(__name__)


def deliver_next(
    store: EventStore,
    notifier: AlertNotifier,
    *,
    retry_seconds: int = DEFAULT_RETRY_SECONDS,
) -> bool:
    """Process one eligible alert and report whether one was found.

    Leave a failed alert pending until its next scheduled retry.
    """
    alert = store.next_alert()
    if alert is None:
        return False

    event_id = int(alert["id"])
    event = parse_event(json.loads(alert["payload"]))
    received_at = str(alert["received_at"])

    try:
        notifier.send(str(event_id), event, received_at)
    except DeliveryError as error:
        store.retry(event_id, retry_seconds)
        log_event(
            LOGGER,
            logging.WARNING,
            "alert_retry",
            event_id=event_id,
            failure=int(alert["failures"]) + 1,
            reason=error.reason,
            stage=error.stage,
            smtp_code=error.smtp_code,
            retryable=error.retryable,
        )
        return True

    sent_at = utc_now()
    # A crash after provider acceptance and before this write can cause
    # a duplicate email on retry; the event_id correlates duplicates.
    store.accept(event_id, notifier.mode.value, sent_at)
    event_name = (
        "alert_simulated"
        if notifier.mode is MailMode.CONSOLE
        else "alert_sent"
    )
    log_event(
        LOGGER,
        logging.INFO,
        event_name,
        event_id=event_id,
        mode=notifier.mode.value,
        received_at=received_at,
        sent_at=sent_at,
    )
    return True


def deliver_alerts(
    store: EventStore,
    notifier: AlertNotifier,
    stop: Event,
) -> None:
    """Poll SQLite for pending alerts until shutdown is requested."""
    while not stop.is_set():
        try:
            if not deliver_next(store, notifier):
                stop.wait(0.1)
        except sqlite3.Error as error:
            log_event(
                LOGGER,
                logging.ERROR,
                "alert_store_unavailable",
                reason=type(error).__name__,
            )
            stop.wait(1.0)
