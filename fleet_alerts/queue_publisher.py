"""Optional Amazon SQS publisher for decoupled emergency alerts."""

import importlib
import json
from typing import Any, Protocol

from .domain import FleetEvent


class QueuePublishError(RuntimeError):
    """Raised when an emergency alert cannot be enqueued in SQS."""


class AlertQueuePublisher(Protocol):
    """Outbound port for enqueueing emergency events for async mail."""

    def publish(
        self,
        event_id: str,
        event: FleetEvent,
        received_at: str,
    ) -> str:
        """Enqueue an emergency event and return the message ID."""


class SqsQueuePublisher:
    """Publish emergency events to SQS with lazy boto3 import."""

    def __init__(
        self,
        queue_url: str,
        *,
        region_name: str = "",
        sqs_client: Any | None = None,
    ) -> None:
        """Store queue configuration and defer boto3 client creation."""
        self.queue_url = queue_url
        self.region_name = region_name
        self._client = sqs_client

    def _get_client(self) -> Any:
        if self._client is None:
            boto3 = importlib.import_module("boto3")
            kwargs: dict[str, str] = {}
            if self.region_name:
                kwargs["region_name"] = self.region_name
            self._client = boto3.client("sqs", **kwargs)
        return self._client

    def publish(
        self,
        event_id: str,
        event: FleetEvent,
        received_at: str,
    ) -> str:
        """Send an emergency payload to SQS and return its MessageId."""
        body = json.dumps(
            {
                "event_id": event_id,
                "received_at": received_at,
                "event": event.to_dict(),
            },
            ensure_ascii=False,
        )
        try:
            response = self._get_client().send_message(
                QueueUrl=self.queue_url,
                MessageBody=body,
            )
        except Exception as error:
            raise QueuePublishError(type(error).__name__) from error
        return str(response.get("MessageId", ""))
