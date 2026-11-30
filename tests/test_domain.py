"""Test boundary parsing and validation for fleet events."""

import unittest

from fleet_alerts.domain import (
    EventType,
    EventValidationError,
    parse_event,
)


class DomainValidationTests(unittest.TestCase):
    """Cover the professor k6 payload and invalid input edge cases."""

    def setUp(self) -> None:
        self.payload = {
            "type": "Emergency",
            "vehicle_plate": "ABC-123",
            "coordinates": {
                "latitude": "3.450000",
                "longitude": "-76.530000",
            },
            "status": "OK",
        }

    def test_accepts_professor_payload_and_normalizes_coordinates(self):
        event = parse_event(self.payload)
        self.assertIs(event.event_type, EventType.EMERGENCY)
        self.assertTrue(event.is_emergency)
        self.assertEqual(event.vehicle_plate, "ABC-123")
        self.assertEqual(event.status, "OK")
        self.assertEqual(event.coordinates.latitude, 3.45)
        self.assertEqual(event.coordinates.longitude, -76.53)

    def test_accepts_position_event_and_numeric_boundaries(self):
        self.payload["type"] = "Position"
        self.payload["coordinates"] = {
            "latitude": -90,
            "longitude": "180.000000",
        }
        event = parse_event(self.payload)
        self.assertIs(event.event_type, EventType.POSITION)
        self.assertFalse(event.is_emergency)
        self.assertEqual(
            event.to_dict()["coordinates"],
            {"latitude": -90.0, "longitude": 180.0},
        )

    def test_rejects_invalid_event_type_or_non_mapping(self):
        for bad_payload in (
            None,
            [],
            "Emergency",
            {**self.payload, "type": "Alert"},
            {**self.payload, "type": 123},
        ):
            with self.subTest(payload=bad_payload):
                with self.assertRaisesRegex(
                    EventValidationError,
                    "type must be Position or Emergency",
                ):
                    parse_event(bad_payload)

    def test_rejects_invalid_coordinates(self):
        for bad_value in (
            "",
            "   ",
            "north",
            "90.000001",
            "-90.1",
            "NaN",
            "Infinity",
            float("nan"),
            float("inf"),
            True,
            None,
        ):
            with self.subTest(latitude=bad_value):
                self.payload["coordinates"]["latitude"] = bad_value
                with self.assertRaisesRegex(
                    EventValidationError,
                    "latitude must be between -90 and 90",
                ):
                    parse_event(self.payload)

    def test_rejects_non_printable_or_blank_text_fields(self):
        for field, value in (
            ("vehicle_plate", ""),
            ("vehicle_plate", "   "),
            ("vehicle_plate", "ABC\n123"),
            ("status", "OK\r\nBcc:evil@example.com"),
        ):
            with self.subTest(field=field, value=value):
                bad = dict(self.payload)
                bad[field] = value
                with self.assertRaises(EventValidationError):
                    parse_event(bad)


if __name__ == "__main__":
    unittest.main()
