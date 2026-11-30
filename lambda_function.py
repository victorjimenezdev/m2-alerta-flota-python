"""AWS Lambda entrypoint for the fleet emergency alert service."""

from typing import Any

from fleet_alerts.lambda_adapter import handle_lambda_event


def lambda_handler(event: object, context: object = None) -> dict[str, Any]:
    """Handle API Gateway, Function URL, SQS or direct invokes."""
    return handle_lambda_event(event, context)
