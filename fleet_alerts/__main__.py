"""Run the local HTTP service with `python3 -m fleet_alerts`."""

from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import sqlite3
from threading import Event, Thread
from urllib.parse import urlsplit

from .config import ConfigError, Settings
from .domain import EventValidationError, parse_event, utc_now
from .logging_utils import configure_logging, log_event
from .notifier import create_notifier
from .store import EventStore
from .worker import deliver_alerts

LOGGER = logging.getLogger(__name__)
MAX_PAYLOAD_BYTES = 16_384
ALLOWED_ROUTES = frozenset({"/events", "/prod/event-notification"})


class FleetHTTPServer(ThreadingHTTPServer):
    """Serve the fleet endpoint with concurrent request handling."""

    # Leave room for the ten k6 virtual users connecting concurrently.
    request_queue_size = 64


class EventHandler(BaseHTTPRequestHandler):
    """Accept fleet events and report whether they were stored."""

    timeout = 5

    def __init__(self, *args: object, store: EventStore, **kwargs: object):
        """Inject the EventStore before handling the HTTP request."""
        self.store = store
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    def log_message(self, format: str, *args: object) -> None:
        """Suppress default access logs so alert logs stay readable."""

    def respond(self, status: HTTPStatus, data: dict[str, object]) -> None:
        """Write the HTTP status code and JSON response payload."""
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        """Validate, persist and acknowledge an incoming fleet event."""
        received_at = utc_now()
        route = urlsplit(self.path).path
        if route not in ALLOWED_ROUTES:
            self.respond(HTTPStatus.NOT_FOUND, {"error": "Unknown route"})
            return
        if self.headers.get_content_type() != "application/json":
            self.respond(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                {"error": "Use application/json"},
            )
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                raise ValueError
        except ValueError:
            self.respond(
                HTTPStatus.BAD_REQUEST,
                {"error": "A positive Content-Length is required"},
            )
            return

        if length > MAX_PAYLOAD_BYTES:
            self.respond(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"error": "Payload too large"},
            )
            return

        try:
            body = self.rfile.read(length)
        except TimeoutError:
            self.respond(
                HTTPStatus.REQUEST_TIMEOUT,
                {"error": "Request body timed out"},
            )
            return
        if len(body) != length:
            self.respond(
                HTTPStatus.BAD_REQUEST,
                {"error": "Request body is incomplete"},
            )
            return

        try:
            event = parse_event(json.loads(body))
        except (EventValidationError, ValueError, RecursionError) as error:
            self.respond(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return

        try:
            event_id = self.store.record(event, received_at)
        except sqlite3.Error as error:
            log_event(
                LOGGER,
                logging.ERROR,
                "event_store_unavailable",
                reason=type(error).__name__,
            )
            self.respond(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "Event could not be saved"},
            )
            return

        if event.is_emergency:
            log_event(
                LOGGER,
                logging.INFO,
                "emergency_received",
                event_id=event_id,
                received_at=received_at,
                message="Emergency request received",
                vehicle_plate=event.vehicle_plate,
                status=event.status,
                latitude=event.coordinates.latitude,
                longitude=event.coordinates.longitude,
            )

        self.respond(
            HTTPStatus.OK,
            {
                "event_id": event_id,
                "type": event.event_type.value,
                "received_at": received_at,
            },
        )


def main() -> None:
    """Start the local HTTP service and background alert worker."""
    try:
        settings = Settings.from_environment()
        configure_logging(settings.log_level)
        notifier = create_notifier(settings)
        store = EventStore(settings.event_db)
        store.initialize()
        server = FleetHTTPServer(
            ("127.0.0.1", settings.port),
            partial(EventHandler, store=store),
        )
    except (
        ConfigError,
        ValueError,
        OverflowError,
        OSError,
        sqlite3.Error,
    ) as error:
        raise SystemExit(f"Cannot start service: {error}") from None

    with server:
        stop = Event()
        worker = Thread(target=deliver_alerts, args=(store, notifier, stop))
        log_event(
            LOGGER,
            logging.INFO,
            "listening",
            port=server.server_port,
            mail_mode=notifier.mode.value,
        )
        worker.start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            log_event(LOGGER, logging.INFO, "service_stopping")
        finally:
            stop.set()
            worker.join()


if __name__ == "__main__":
    main()
