"""Store fleet events and pending alerts in one SQLite transaction."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

from .domain import FleetEvent


class EventStore:
    """Keep fleet events and their delivery state in one SQLite file."""

    def __init__(self, path: Path) -> None:
        """Set the path used for each SQLite connection."""
        self.path = path

    def connect(self) -> sqlite3.Connection:
        """Open a SQLite connection with busy timeout enabled."""
        connection = sqlite3.connect(self.path, timeout=2.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 2000;")
        return connection

    def initialize(self) -> None:
        """Initialize SQLite with WAL mode and a pending-alert index."""
        with closing(self.connect()) as connection:
            connection.executescript("""
                PRAGMA journal_mode = WAL;
                PRAGMA synchronous = NORMAL;
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY,
                    type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    delivery TEXT NOT NULL,
                    retry_at REAL NOT NULL DEFAULT 0,
                    failures INTEGER NOT NULL DEFAULT 0,
                    accepted_at TEXT
                );
                CREATE INDEX IF NOT EXISTS pending_alerts
                    ON events (retry_at, id) WHERE delivery = 'pending';
            """)

    def record(self, event: FleetEvent, received_at: str) -> int:
        """Save an event and its initial delivery state atomically.

        Return the identifier after the transaction commits.
        """
        state = "pending" if event.is_emergency else "not_required"
        with closing(self.connect()) as connection, connection:
            cursor = connection.execute(
                "INSERT INTO events (type, payload, received_at, delivery) "
                "VALUES (?, ?, ?, ?)",
                (
                    event.event_type.value,
                    json.dumps(event.to_dict(), ensure_ascii=False),
                    received_at,
                    state,
                ),
            )
            if cursor.lastrowid is None:
                raise sqlite3.OperationalError("Missing inserted row id")
            return int(cursor.lastrowid)

    def next_alert(self) -> sqlite3.Row | None:
        """Find one eligible alert for the local delivery worker."""
        with closing(self.connect()) as connection:
            return connection.execute(
                "SELECT id, payload, received_at, failures FROM events "
                "WHERE delivery = 'pending' AND retry_at <= ? "
                "ORDER BY retry_at, id LIMIT 1",
                (time.time(),),
            ).fetchone()

    def retry(self, event_id: int, delay_seconds: int) -> None:
        """Save a failed attempt and schedule the next retry."""
        with closing(self.connect()) as connection, connection:
            connection.execute(
                "UPDATE events SET failures = failures + 1, retry_at = ? "
                "WHERE id = ?",
                (time.time() + delay_seconds, event_id),
            )

    def accept(self, event_id: int, mode: str, accepted_at: str) -> None:
        """Record when the provider or simulator accepted an alert."""
        with closing(self.connect()) as connection, connection:
            connection.execute(
                "UPDATE events SET delivery = ?, accepted_at = ? WHERE id = ?",
                (mode, accepted_at, event_id),
            )
