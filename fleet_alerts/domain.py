"""Domain models and boundary validation for fleet events."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
import math

MAX_VEHICLE_PLATE_LENGTH = 32
MAX_STATUS_LENGTH = 40
MAX_LATITUDE = 90.0
MAX_LONGITUDE = 180.0


class EventValidationError(ValueError):
    """Raised when an incoming fleet payload fails validation."""


class EventType(StrEnum):
    """Supported fleet telemetry event types."""

    POSITION = "Position"
    EMERGENCY = "Emergency"


@dataclass(frozen=True, slots=True)
class Coordinates:
    """Validated geographic coordinates in decimal degrees."""

    latitude: float
    longitude: float

    def to_dict(self) -> dict[str, float]:
        """Serialize coordinates as a JSON-compatible dictionary."""
        return {
            "latitude": self.latitude,
            "longitude": self.longitude,
        }


@dataclass(frozen=True, slots=True)
class FleetEvent:
    """Validated vehicle telemetry or emergency event."""

    event_type: EventType
    vehicle_plate: str
    coordinates: Coordinates
    status: str

    @property
    def is_emergency(self) -> bool:
        """Return True when this event must trigger an alert."""
        return self.event_type is EventType.EMERGENCY

    def to_dict(self) -> dict[str, object]:
        """Serialize the event as a JSON-compatible dictionary."""
        return {
            "type": self.event_type.value,
            "vehicle_plate": self.vehicle_plate,
            "coordinates": self.coordinates.to_dict(),
            "status": self.status,
        }


def utc_now() -> str:
    """Return a UTC ISO-8601 timestamp with millisecond precision."""
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _parse_text_field(
    payload: dict[object, object], name: str, limit: int
) -> str:
    value = payload.get(name)
    if (
        not isinstance(value, str)
        or not 1 <= len(value.strip()) <= limit
        or not value.isprintable()
    ):
        raise EventValidationError(
            f"{name} must contain 1 to {limit} printable characters"
        )
    return value.strip()


def _parse_coordinate(raw_value: object, name: str, limit: float) -> float:
    if isinstance(raw_value, bool):
        raise EventValidationError(
            f"{name} must be between {-int(limit)} and {int(limit)}"
        )
    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        if not stripped:
            raise EventValidationError(
                f"{name} must be between {-int(limit)} and {int(limit)}"
            )
        try:
            value = float(stripped)
        except ValueError:
            raise EventValidationError(
                f"{name} must be between {-int(limit)} and {int(limit)}"
            ) from None
    elif isinstance(raw_value, (int, float)) and -limit <= raw_value <= limit:
        value = float(raw_value)
    else:
        raise EventValidationError(
            f"{name} must be between {-int(limit)} and {int(limit)}"
        )

    if not math.isfinite(value) or not -limit <= value <= limit:
        raise EventValidationError(
            f"{name} must be between {-int(limit)} and {int(limit)}"
        )
    return value


def parse_event(payload: object) -> FleetEvent:
    """Parse and validate a raw payload into an immutable FleetEvent.

    Accept numeric coordinates and decimal strings sent by the k6 load
    script. Raise EventValidationError for malformed or out-of-range
    values.
    """
    if not isinstance(payload, dict):
        raise EventValidationError("type must be Position or Emergency")

    event_type_str = payload.get("type")
    if not isinstance(event_type_str, str):
        raise EventValidationError("type must be Position or Emergency")
    try:
        event_type = EventType(event_type_str)
    except ValueError:
        raise EventValidationError(
            "type must be Position or Emergency"
        ) from None

    vehicle_plate = _parse_text_field(
        payload, "vehicle_plate", MAX_VEHICLE_PLATE_LENGTH
    )
    status = _parse_text_field(payload, "status", MAX_STATUS_LENGTH)

    raw_coordinates = payload.get("coordinates")
    if not isinstance(raw_coordinates, dict):
        raise EventValidationError("coordinates must be an object")

    lat_value = raw_coordinates.get("latitude")
    lon_value = raw_coordinates.get("longitude")
    if "latitude" not in raw_coordinates or "longitude" not in raw_coordinates:
        raise EventValidationError(
            "coordinates must contain latitude and longitude"
        )

    coordinates = Coordinates(
        latitude=_parse_coordinate(lat_value, "latitude", MAX_LATITUDE),
        longitude=_parse_coordinate(lon_value, "longitude", MAX_LONGITUDE),
    )
    return FleetEvent(
        event_type=event_type,
        vehicle_plate=vehicle_plate,
        coordinates=coordinates,
        status=status,
    )
