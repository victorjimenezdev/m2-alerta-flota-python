"""Fleet event ingestion and emergency alert notification package."""

from .config import ConfigError, MailMode, Settings, load_dotenv
from .domain import (
    Coordinates,
    EventType,
    EventValidationError,
    FleetEvent,
    parse_event,
    utc_now,
)
from .lambda_adapter import handle_lambda_event
from .notifier import AlertNotifier, DeliveryError, create_notifier
from .service import EventResult, FleetAlertService

__all__ = [
    "AlertNotifier",
    "ConfigError",
    "Coordinates",
    "DeliveryError",
    "EventResult",
    "EventType",
    "EventValidationError",
    "FleetAlertService",
    "FleetEvent",
    "MailMode",
    "Settings",
    "create_notifier",
    "handle_lambda_event",
    "load_dotenv",
    "parse_event",
    "utc_now",
]
