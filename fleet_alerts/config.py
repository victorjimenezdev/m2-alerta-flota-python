"""Environment configuration and stdlib .env loading."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from email.errors import HeaderParseError
from email.headerregistry import Address
from enum import StrEnum
import os
from pathlib import Path

DEFAULT_PORT = 8082
DEFAULT_SMTP_HOST = "smtp.gmail.com"
DEFAULT_SMTP_PORT = 465
DEFAULT_SMTP_TIMEOUT_SECONDS = 5.0
DEFAULT_RETRY_SECONDS = 5
DEFAULT_SQS_BATCH_SIZE = 10
MAX_PORT = 65_535
MIN_SQS_BATCH_SIZE = 1
MAX_SQS_BATCH_SIZE = 100


class ConfigError(ValueError):
    """Raised when runtime settings are missing or invalid."""


class MailMode(StrEnum):
    """Supported alert notification backends."""

    CONSOLE = "console"
    SMTP = "smtp"
    GMAIL_API = "gmail"


def _strip_inline_comment(value: str) -> str:
    for index, char in enumerate(value):
        if char == "#" and (index == 0 or value[index - 1].isspace()):
            return value[:index].rstrip()
    return value.rstrip()


def _parse_dotenv_value(raw_value: str) -> str:
    value = raw_value.strip()
    if not value:
        return ""
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        inner = value[1:-1]
        return (
            inner.replace('\\"', '"')
            .replace("\\n", "\n")
            .replace("\\\\", "\\")
        )
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1]
    return _strip_inline_comment(value)


def parse_dotenv_lines(lines: list[str]) -> dict[str, str]:
    """Parse KEY=VALUE lines from a .env file into a dictionary."""
    parsed: dict[str, str] = {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if (
            not key
            or not all(ch.isalnum() or ch == "_" for ch in key)
            or key[0].isdigit()
        ):
            continue
        parsed[key] = _parse_dotenv_value(raw_value)
    return parsed


def default_dotenv_candidates() -> tuple[Path, ...]:
    """Return candidate .env paths for local runs and AWS Lambda."""
    candidates: list[Path] = []
    explicit = os.environ.get("ENV_FILE", "").strip()
    if explicit:
        candidates.append(Path(explicit))
    package_root = Path(__file__).resolve().parent.parent
    for candidate in (Path.cwd() / ".env", package_root / ".env"):
        if candidate not in candidates:
            candidates.append(candidate)
    return tuple(candidates)


def load_dotenv(
    path: Path | None = None,
    *,
    override: bool = False,
) -> Path | None:
    """Load variables from a .env file without overwriting OS variables.

    Existing process environment variables win by default so AWS Lambda
    configuration can override bundled .env values.
    """
    candidates = (path,) if path is not None else default_dotenv_candidates()
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            raw_lines = candidate.read_text(encoding="utf-8").splitlines()
        except OSError as error:
            raise ConfigError(
                f"Cannot read {candidate.name}: {type(error).__name__}"
            ) from error
        entries = parse_dotenv_lines(raw_lines)
        for key, value in entries.items():
            if override or key not in os.environ:
                os.environ[key] = value
        return candidate
    return None


def _parse_address(raw_value: str | None, field_name: str) -> Address:
    value = (raw_value or "").strip()
    if not value:
        raise ConfigError(f"{field_name} is required")
    try:
        address = Address(addr_spec=value)
    except (HeaderParseError, ValueError) as error:
        raise ConfigError(
            f"{field_name} must be a valid email address"
        ) from error
    if not address.domain or not address.username:
        raise ConfigError(f"{field_name} must be a valid email address")
    return address


def _parse_port(raw_value: str | None, default: int, name: str) -> int:
    text = (raw_value or "").strip()
    if not text:
        return default
    try:
        port = int(text)
    except ValueError as error:
        raise ConfigError(f"{name} must be an integer port") from error
    if not 1 <= port <= MAX_PORT:
        raise ConfigError(f"{name} must be between 1 and {MAX_PORT}")
    return port


def _parse_positive_float(
    raw_value: str | None, default: float, name: str
) -> float:
    text = (raw_value or "").strip()
    if not text:
        return default
    try:
        parsed = float(text)
    except ValueError as error:
        raise ConfigError(f"{name} must be a positive number") from error
    if parsed <= 0:
        raise ConfigError(f"{name} must be greater than zero")
    return parsed


def _parse_bool(raw_value: str | None, default: bool, name: str) -> bool:
    text = (raw_value or "").strip().lower()
    if not text:
        return default
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false")


@dataclass(frozen=True, slots=True)
class Settings:
    """Validated runtime settings for local server and AWS Lambda."""

    mail_mode: MailMode = MailMode.CONSOLE
    alert_from: Address | None = None
    alert_to: Address | None = None
    smtp_host: str = DEFAULT_SMTP_HOST
    smtp_port: int = DEFAULT_SMTP_PORT
    smtp_use_ssl: bool = True
    smtp_user: str = ""
    smtp_password: str = field(default="", repr=False)
    gmail_access_token: str = field(default="", repr=False)
    smtp_timeout_seconds: float = DEFAULT_SMTP_TIMEOUT_SECONDS
    emergency_queue_url: str = ""
    aws_region: str = ""
    port: int = DEFAULT_PORT
    event_db: Path = Path("fleet.sqlite")
    log_level: str = "INFO"
    sqs_batch_size: int = DEFAULT_SQS_BATCH_SIZE

    @classmethod
    def from_environment(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        dotenv_path: Path | None = None,
        load_env_file: bool = True,
    ) -> "Settings":
        """Build validated settings from .env and process env."""
        if env is None:
            if load_env_file:
                load_dotenv(dotenv_path)
            source: Mapping[str, str] = os.environ
        else:
            source = env

        raw_mode = source.get("MAIL_MODE", MailMode.CONSOLE.value).strip()
        try:
            mail_mode = MailMode(raw_mode.lower())
        except ValueError as error:
            raise ConfigError(
                "MAIL_MODE must be console, smtp or gmail"
            ) from error

        port = _parse_port(source.get("PORT"), DEFAULT_PORT, "PORT")
        timeout = _parse_positive_float(
            source.get("SMTP_TIMEOUT_SECONDS"),
            DEFAULT_SMTP_TIMEOUT_SECONDS,
            "SMTP_TIMEOUT_SECONDS",
        )
        event_db = Path(
            source.get("EVENT_DB", "fleet.sqlite").strip() or "fleet.sqlite"
        )
        queue_url = source.get("EMERGENCY_QUEUE_URL", "").strip()
        aws_region = (
            source.get("AWS_REGION", "").strip()
            or source.get("AWS_DEFAULT_REGION", "").strip()
        )
        log_level = source.get("LOG_LEVEL", "INFO").strip().upper() or "INFO"

        sqs_batch_size = _parse_port(
            source.get("SQS_BATCH_SIZE"),
            DEFAULT_SQS_BATCH_SIZE,
            "SQS_BATCH_SIZE",
        )
        if not (MIN_SQS_BATCH_SIZE <= sqs_batch_size <= MAX_SQS_BATCH_SIZE):
            raise ConfigError(
                f"SQS_BATCH_SIZE must be between {MIN_SQS_BATCH_SIZE} "
                f"and {MAX_SQS_BATCH_SIZE}"
            )

        if mail_mode is MailMode.CONSOLE:
            return cls(
                mail_mode=mail_mode,
                smtp_timeout_seconds=timeout,
                emergency_queue_url=queue_url,
                aws_region=aws_region,
                port=port,
                event_db=event_db,
                log_level=log_level,
                sqs_batch_size=sqs_batch_size,
            )

        if mail_mode is MailMode.SMTP:
            smtp_host = source.get("SMTP_HOST", DEFAULT_SMTP_HOST).strip()
            if not smtp_host or not smtp_host.isascii():
                raise ConfigError("SMTP_HOST must be a non-empty ASCII host")
            smtp_port = _parse_port(
                source.get("SMTP_PORT"), DEFAULT_SMTP_PORT, "SMTP_PORT"
            )
            default_ssl = smtp_port == DEFAULT_SMTP_PORT
            smtp_use_ssl = _parse_bool(
                source.get("SMTP_USE_SSL"), default_ssl, "SMTP_USE_SSL"
            )
            smtp_user = source.get("SMTP_USER", "").strip()
            smtp_password = source.get("SMTP_PASSWORD", "").strip()
            if not smtp_user or not smtp_password:
                raise ConfigError(
                    "SMTP mode requires SMTP_USER and SMTP_PASSWORD"
                )
            sender = _parse_address(
                source.get("ALERT_FROM")
                or source.get("GMAIL_FROM")
                or smtp_user,
                "ALERT_FROM",
            )
            recipient = _parse_address(
                source.get("ALERT_TO") or smtp_user,
                "ALERT_TO",
            )
            return cls(
                mail_mode=mail_mode,
                alert_from=sender,
                alert_to=recipient,
                smtp_host=smtp_host,
                smtp_port=smtp_port,
                smtp_use_ssl=smtp_use_ssl,
                smtp_user=smtp_user,
                smtp_password=smtp_password,
                smtp_timeout_seconds=timeout,
                emergency_queue_url=queue_url,
                aws_region=aws_region,
                port=port,
                event_db=event_db,
                log_level=log_level,
                sqs_batch_size=sqs_batch_size,
            )

        sender = _parse_address(
            source.get("GMAIL_FROM") or source.get("ALERT_FROM"),
            "GMAIL_FROM",
        )
        recipient = _parse_address(source.get("ALERT_TO"), "ALERT_TO")
        token = source.get("GMAIL_ACCESS_TOKEN", "").strip()
        if not token or not token.isascii() or not token.isprintable():
            raise ConfigError(
                "Gmail mode requires an ASCII GMAIL_ACCESS_TOKEN"
            )
        return cls(
            mail_mode=mail_mode,
            alert_from=sender,
            alert_to=recipient,
            gmail_access_token=token,
            smtp_timeout_seconds=timeout,
            emergency_queue_url=queue_url,
            aws_region=aws_region,
            port=port,
            event_db=event_db,
            log_level=log_level,
            sqs_batch_size=sqs_batch_size,
        )
