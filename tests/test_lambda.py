"""Test AWS Lambda handler across API Gateway, SQS and error paths."""

from base64 import b64encode
import json
import os
import unittest
from unittest.mock import patch

from fleet_alerts.config import MailMode
from fleet_alerts.domain import FleetEvent
from fleet_alerts.lambda_adapter import (
    handle_lambda_event,
    reset_default_service,
)
from fleet_alerts.notifier import ConsoleNotifier, DeliveryError
from fleet_alerts.service import FleetAlertService
from lambda_function import lambda_handler


class RecordingNotifier:
    """In-memory notifier stub for verifying Lambda invocations."""

    mode = MailMode.SMTP

    def __init__(self, failures_before_success: int = 0) -> None:
        """Configure how many transient failures run before success."""
        self.failures_remaining = failures_before_success
        self.sent: list[tuple[str, FleetEvent, str]] = []

    def send(
        self,
        event_id: str,
        event: FleetEvent,
        received_at: str,
    ) -> None:
        """Record sent alerts or fail for the configured retries."""
        if self.failures_remaining > 0:
            self.failures_remaining -= 1
            raise DeliveryError("TimeoutError", retryable=True)
        self.sent.append((event_id, event, received_at))


class RecordingQueue:
    """In-memory queue publisher stub for SQS async mode tests."""

    def __init__(self) -> None:
        """Initialize the in-memory list of published messages."""
        self.messages: list[tuple[str, FleetEvent, str]] = []

    def publish(
        self,
        event_id: str,
        event: FleetEvent,
        received_at: str,
    ) -> str:
        """Store the published event and return a deterministic ID."""
        self.messages.append((event_id, event, received_at))
        return f"sqs-msg-{len(self.messages)}"


class LambdaAdapterTests(unittest.TestCase):
    """Exercise API Gateway v1/v2, direct invokes and SQS events."""

    def setUp(self) -> None:
        self.position_payload = {
            "type": "Position",
            "vehicle_plate": "ABC-123",
            "coordinates": {"latitude": "12.345", "longitude": "67.890"},
            "status": "OK",
        }
        self.emergency_payload = {
            **self.position_payload,
            "type": "Emergency",
            "vehicle_plate": "EMG-999",
        }

    def test_apigw_v1_position_returns_200_without_calling_notifier(self):
        notifier = RecordingNotifier()
        service = FleetAlertService(notifier, retry_delay_seconds=0)
        event = {
            "httpMethod": "POST",
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(self.position_payload),
            "isBase64Encoded": False,
        }
        response = handle_lambda_event(event, service=service)
        body = json.loads(response["body"])

        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(body["type"], "Position")
        self.assertEqual(body["alert_delivery"], "not_required")
        self.assertEqual(notifier.sent, [])

    def test_apigw_v2_base64_emergency_logs_and_retries_transient_error(self):
        notifier = RecordingNotifier(failures_before_success=1)
        service = FleetAlertService(notifier, retry_delay_seconds=0)
        encoded = b64encode(
            json.dumps(self.emergency_payload).encode("utf-8")
        ).decode("ascii")
        event = {
            "requestContext": {"http": {"method": "POST"}},
            "headers": {"content-type": "application/json; charset=utf-8"},
            "body": encoded,
            "isBase64Encoded": True,
        }
        with self.assertLogs("fleet_alerts.service", level="INFO") as logs:
            response = handle_lambda_event(event, service=service)

        body = json.loads(response["body"])
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(body["alert_delivery"], "sent")
        self.assertIn("alert_sent_at", body)
        self.assertEqual(len(notifier.sent), 1)
        joined = "\n".join(logs.output)
        self.assertIn("emergency_received", joined)
        self.assertIn("alert_delivery_retrying", joined)
        self.assertIn("alert_sent", joined)

    def test_sqs_async_enqueue_and_partial_batch_consumer(self):
        queue = RecordingQueue()
        ingest_service = FleetAlertService(
            ConsoleNotifier(),
            queue_publisher=queue,
            retry_delay_seconds=0,
        )
        enqueue_response = handle_lambda_event(
            self.emergency_payload, service=ingest_service
        )
        enqueue_body = json.loads(enqueue_response["body"])
        self.assertEqual(enqueue_response["statusCode"], 200)
        self.assertEqual(enqueue_body["alert_delivery"], "queued")
        self.assertEqual(len(queue.messages), 1)

        notifier = RecordingNotifier()
        worker_service = FleetAlertService(notifier, retry_delay_seconds=0)
        sqs_event = {
            "Records": [
                {
                    "messageId": "m-ok",
                    "eventSource": "aws:sqs",
                    "body": json.dumps(
                        {
                            "event_id": "evt-ok",
                            "received_at": "2026-12-01T12:00:00.000+00:00",
                            "event": self.emergency_payload,
                        }
                    ),
                },
                {
                    "messageId": "m-bad",
                    "eventSource": "aws:sqs",
                    "body": "{invalid json",
                },
            ]
        }
        with self.assertLogs("fleet_alerts.lambda_adapter", level="ERROR"):
            batch_result = handle_lambda_event(
                sqs_event, service=worker_service
            )
        self.assertEqual(
            batch_result, {"batchItemFailures": [{"itemIdentifier": "m-bad"}]}
        )
        self.assertEqual(len(notifier.sent), 1)

    def test_parallel_batch_retries_only_failed_messages(self):
        class SelectiveNotifier(RecordingNotifier):
            """Reject one delivery without contacting a provider."""

            def send(self, event_id, event, received_at):
                if event_id == "failed":
                    raise DeliveryError("Rejected", retryable=False)
                super().send(event_id, event, received_at)

        notifier = SelectiveNotifier()
        service = FleetAlertService(notifier, retry_delay_seconds=0)
        records = [
            {
                "messageId": name,
                "eventSource": "aws:sqs",
                "body": json.dumps(self.emergency_payload),
            }
            for name in ("sent", "failed")
        ]
        with self.assertLogs("fleet_alerts.service", level="ERROR"):
            result = handle_lambda_event({"Records": records}, service=service)
        self.assertEqual(
            result, {"batchItemFailures": [{"itemIdentifier": "failed"}]}
        )
        self.assertEqual([item[0] for item in notifier.sent], ["sent"])

    def test_http_validation_error_status_codes(self):
        service = FleetAlertService(ConsoleNotifier(), retry_delay_seconds=0)
        wrong_method = handle_lambda_event(
            {"httpMethod": "GET"}, service=service
        )
        self.assertEqual(wrong_method["statusCode"], 405)

        wrong_type = handle_lambda_event(
            {
                "httpMethod": "POST",
                "headers": {"Content-Type": "text/plain"},
                "body": "hello",
            },
            service=service,
        )
        self.assertEqual(wrong_type["statusCode"], 415)

        too_large = handle_lambda_event(
            {
                "httpMethod": "POST",
                "headers": {"Content-Type": "application/json"},
                "body": "x" * 20_000,
            },
            service=service,
        )
        self.assertEqual(too_large["statusCode"], 413)

        bad_payload = handle_lambda_event(
            {
                "httpMethod": "POST",
                "headers": {"Content-Type": "application/json"},
                "body": json.dumps({"type": "Unknown"}),
            },
            service=service,
        )
        self.assertEqual(bad_payload["statusCode"], 400)

    def test_top_level_lambda_handler_handles_direct_test_event(self):
        reset_default_service()
        self.addCleanup(reset_default_service)
        with patch.dict(os.environ, {"MAIL_MODE": "console"}, clear=True):
            response = lambda_handler(self.position_payload, None)
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(json.loads(response["body"])["type"], "Position")


if __name__ == "__main__":
    unittest.main()
