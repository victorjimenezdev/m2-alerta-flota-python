"""Test local SQLite outbox recovery and HTTP endpoint integration."""

from contextlib import closing
from functools import partial
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen

from fleet_alerts.__main__ import EventHandler, FleetHTTPServer
from fleet_alerts.domain import parse_event
from fleet_alerts.notifier import ConsoleNotifier, DeliveryError
from fleet_alerts.store import EventStore
from fleet_alerts.worker import deliver_next


class LocalServiceTests(unittest.TestCase):
    """Verify SQLite WAL persistence, retry worker and HTTP server."""

    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = EventStore(Path(directory.name) / "fleet.sqlite")
        self.store.initialize()
        self.received_at = "2026-12-01T00:00:00.000+00:00"
        self.emergency = parse_event(
            {
                "type": "Emergency",
                "vehicle_plate": "ABC-123",
                "status": "OK",
                "coordinates": {"latitude": 3.45, "longitude": -76.53},
            }
        )

    def test_only_emergency_creates_pending_alert(self):
        position = parse_event(
            {**self.emergency.to_dict(), "type": "Position"}
        )
        position_id = self.store.record(position, self.received_at)
        self.assertIsNone(self.store.next_alert())
        emergency_id = self.store.record(self.emergency, self.received_at)
        self.assertNotEqual(position_id, emergency_id)
        pending = self.store.next_alert()
        self.assertIsNotNone(pending)
        assert pending is not None
        self.assertEqual(pending["id"], emergency_id)

    def test_failed_alert_recovers_after_restart(self):
        event_id = self.store.record(self.emergency, self.received_at)
        notifier = ConsoleNotifier()
        with patch("fleet_alerts.store.time.time", return_value=100.0):
            with (
                patch.object(
                    ConsoleNotifier,
                    "send",
                    side_effect=DeliveryError("TimeoutError"),
                ),
                self.assertLogs("fleet_alerts.worker", level="WARNING"),
            ):
                self.assertTrue(deliver_next(self.store, notifier))
            self.assertIsNone(self.store.next_alert())

        restarted = EventStore(self.store.path)
        restarted.initialize()
        with patch("fleet_alerts.store.time.time", return_value=106.0):
            pending = restarted.next_alert()
            self.assertIsNotNone(pending)
            assert pending is not None
            self.assertEqual(pending["id"], event_id)
            with self.assertLogs("fleet_alerts.worker", level="INFO"):
                self.assertTrue(deliver_next(restarted, notifier))

        with closing(restarted.connect()) as connection:
            saved = connection.execute(
                "SELECT delivery, failures, accepted_at FROM events "
                "WHERE id = ?",
                (event_id,),
            ).fetchone()
        self.assertEqual(
            (saved["delivery"], saved["failures"]), ("console", 1)
        )
        self.assertIsNotNone(saved["accepted_at"])
        self.assertIsNone(restarted.next_alert())

    def test_local_http_endpoint_accepts_professor_route(self):
        server = FleetHTTPServer(
            ("127.0.0.1", 0),
            partial(EventHandler, store=self.store),
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        url = (
            f"http://127.0.0.1:{server.server_port}"
            "/prod/event-notification?source=k6"
        )
        request = Request(
            url,
            data=json.dumps(self.emergency.to_dict()).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertLogs("fleet_alerts.__main__", level="INFO") as logs:
            with urlopen(request, timeout=3) as response:
                status = response.status
                body = json.loads(response.read().decode("utf-8"))

        self.assertEqual(status, 200)
        self.assertIsInstance(body["event_id"], int)
        self.assertEqual(body["type"], "Emergency")
        self.assertIn("emergency_received", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
