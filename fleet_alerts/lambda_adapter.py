"""AWS Lambda adapter for API Gateway, Function URL and SQS events."""

from base64 import b64decode
import binascii
from http import HTTPStatus
import json
import logging
from typing import Any

from .config import ConfigError, Settings
from .domain import EventValidationError, utc_now
from .logging_utils import configure_logging, log_event
from .notifier import DeliveryError, create_notifier
from .queue_publisher import QueuePublishError, SqsQueuePublisher
from .service import FleetAlertService

LOGGER = logging.getLogger(__name__)
MAX_PAYLOAD_BYTES = 16_384

_CACHED_SERVICE: FleetAlertService | None = None
_COMMON_HEADERS = {
    "Content-Type": "application/json",
    "X-Content-Type-Options": "nosniff",
}


def build_service(settings: Settings | None = None) -> FleetAlertService:
    """Create a FleetAlertService and configure root logging."""
    resolved = settings or Settings.from_environment()
    configure_logging(resolved.log_level)
    notifier = create_notifier(resolved)

    queue_publisher = (
        SqsQueuePublisher(
            resolved.emergency_queue_url,
            region_name=resolved.aws_region,
        )
        if resolved.emergency_queue_url
        else None
    )
    return FleetAlertService(notifier, queue_publisher=queue_publisher)


def get_default_service() -> FleetAlertService:
    """Return a warm-cached FleetAlertService for AWS Lambda reuse."""
    global _CACHED_SERVICE
    if _CACHED_SERVICE is None:
        _CACHED_SERVICE = build_service()
    return _CACHED_SERVICE


def reset_default_service() -> None:
    """Clear the cached service instance, primarily for unit tests."""
    global _CACHED_SERVICE
    _CACHED_SERVICE = None


def _proxy_response(status: HTTPStatus, payload: dict[str, object]) -> dict:
    return {
        "statusCode": int(status),
        "headers": _COMMON_HEADERS,
        "body": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
    }


def _extract_http_method(event: dict[str, Any]) -> str | None:
    method = event.get("httpMethod")
    if isinstance(method, str):
        return method.upper()
    request_context = event.get("requestContext")
    if isinstance(request_context, dict):
        http_info = request_context.get("http")
        if isinstance(http_info, dict):
            v2_method = http_info.get("method")
            if isinstance(v2_method, str):
                return v2_method.upper()
    return None


def _extract_content_type(event: dict[str, Any]) -> str | None:
    headers = event.get("headers")
    if not isinstance(headers, dict):
        return None
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == "content-type":
            if isinstance(value, str):
                return value.split(";", 1)[0].strip().lower()
    return None


def _decode_http_body(event: dict[str, Any]) -> bytes:
    raw_body = event.get("body")
    if raw_body is None or raw_body == "":
        raise EventValidationError("Request body is required")
    if isinstance(raw_body, dict):
        return json.dumps(raw_body, separators=(",", ":")).encode("utf-8")
    if not isinstance(raw_body, str):
        raise EventValidationError("Request body must be a JSON string")
    if event.get("isBase64Encoded"):
        try:
            return b64decode(raw_body, validate=True)
        except (binascii.Error, ValueError) as error:
            raise EventValidationError(
                "Invalid base64 request body"
            ) from error
    return raw_body.encode("utf-8")


def _handle_sqs_event(
    event: dict[str, Any],
    service: FleetAlertService,
) -> dict[str, list[dict[str, str]]]:
    """Process SQS batch, collecting failures for Lambda retry.

    Ignore positions and return malformed records for retry.
    """
    failures: list[dict[str, str]] = []
    batch_to_send: list[tuple[str, str, object, str]] = []

    for record in event.get("Records", []):
        message_id = str(record.get("messageId", ""))
        try:
            body = json.loads(record.get("body", ""))
            if not isinstance(body, dict):
                raise ValueError("Invalid SQS message")
            event_id = str(body.get("event_id") or message_id)
            received_at = str(body.get("received_at") or utc_now())
            payload = body.get("event", body)

            if not isinstance(payload, dict):
                raise ValueError("Invalid event")
            if payload.get("type") == "Position":
                continue
            if payload.get("type") != "Emergency":
                raise ValueError("Unknown event type")
            log_event(
                LOGGER,
                logging.INFO,
                "queued_emergency_received",
                event_id=event_id,
                message_id=message_id,
                received_at=received_at,
            )
            batch_to_send.append((event_id, message_id, payload, received_at))
        except (ValueError, TypeError, KeyError) as error:
            log_event(
                LOGGER,
                logging.ERROR,
                "sqs_record_failed",
                message_id=message_id,
                reason=f"ParseError: {type(error).__name__}",
            )
            failures.append({"itemIdentifier": message_id})

    failures.extend(
        {"itemIdentifier": failed}
        for failed in service.deliver_queued_batch(batch_to_send)
    )
    return {"batchItemFailures": failures}


def _handle_http_event(
    event: dict[str, Any],
    service: FleetAlertService,
) -> dict[str, Any]:
    method = _extract_http_method(event)
    if method == "OPTIONS":
        return {
            "statusCode": int(HTTPStatus.NO_CONTENT),
            "headers": {"Allow": "POST, OPTIONS"},
            "body": "",
        }
    if method != "POST":
        return _proxy_response(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {"error": "Only POST requests are allowed"},
        )

    content_type = _extract_content_type(event)
    if content_type is not None and content_type != "application/json":
        return _proxy_response(
            HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
            {"error": "Use application/json"},
        )

    try:
        raw_bytes = _decode_http_body(event)
    except EventValidationError as error:
        return _proxy_response(HTTPStatus.BAD_REQUEST, {"error": str(error)})

    if len(raw_bytes) > MAX_PAYLOAD_BYTES:
        return _proxy_response(
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            {"error": "Payload too large"},
        )

    try:
        payload = json.loads(raw_bytes)

        result = service.process_event(payload)
    except (EventValidationError, ValueError, RecursionError) as error:
        return _proxy_response(HTTPStatus.BAD_REQUEST, {"error": str(error)})
    except (DeliveryError, QueuePublishError):
        return _proxy_response(
            HTTPStatus.BAD_GATEWAY,
            {"error": "Emergency notification could not be delivered"},
        )

    return _proxy_response(HTTPStatus.OK, result.to_dict())


def handle_lambda_event(
    event: object,
    context: object = None,
    *,
    service: FleetAlertService | None = None,
) -> dict[str, Any]:
    """Dispatch API Gateway, Function URL, SQS or direct events."""
    _ = context
    if not isinstance(event, dict):
        return _proxy_response(
            HTTPStatus.BAD_REQUEST,
            {"error": "Lambda event must be a JSON object"},
        )

    try:
        active_service = service or get_default_service()
    except ConfigError as error:
        log_event(
            LOGGER,
            logging.ERROR,
            "configuration_error",
            reason=str(error),
        )
        return _proxy_response(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            {"error": "Service configuration error"},
        )

    records = event.get("Records")
    if isinstance(records, list) and any(
        isinstance(item, dict) and item.get("eventSource") == "aws:sqs"
        for item in records
    ):
        return _handle_sqs_event(event, active_service)

    if _extract_http_method(event) is not None or "body" in event:
        if _extract_http_method(event) is None:
            event = {**event, "httpMethod": "POST"}
        return _handle_http_event(event, active_service)

    try:
        result = active_service.process_event(event)
    except EventValidationError as error:
        return _proxy_response(HTTPStatus.BAD_REQUEST, {"error": str(error)})
    except (DeliveryError, QueuePublishError):
        return _proxy_response(
            HTTPStatus.BAD_GATEWAY,
            {"error": "Emergency notification could not be delivered"},
        )
    return _proxy_response(HTTPStatus.OK, result.to_dict())
