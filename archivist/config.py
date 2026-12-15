"""Centralized configuration, loaded from the environment (and optional .env).

Environment variables always win over values in ``.env``. ``.env`` is optional
and is never created or rewritten by the application.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from .eligibility import EligibilityRules
from .errors import ConfigError

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(value: str | None, default: int, *, minimum: int = 0) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ConfigError(f"expected an integer, got {value!r}") from exc
    return max(minimum, parsed)


def _float(value: str | None, default: float, *, minimum: float = 0.0) -> float:
    if value is None or value.strip() == "":
        return default
    try:
        parsed = float(value)
    except ValueError as exc:
        raise ConfigError(f"expected a number, got {value!r}") from exc
    return max(minimum, parsed)


def _path(value: str | None, default: Path) -> Path:
    if value is None or value.strip() == "":
        return default
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = PROJECT_ROOT / candidate
    return candidate.resolve()


def _optional_path(value: str | None) -> Path | None:
    if value is None or value.strip() == "":
        return None
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = PROJECT_ROOT / candidate
    return candidate.resolve()


def _normalize_base_url(value: str) -> str:
    url = (value or "").strip().rstrip("/")
    if url.endswith("/chat/completions"):
        url = url[: -len("/chat/completions")]
    return url


def chat_completions_url(base_url: str) -> str:
    """Return the chat-completions endpoint for a configured base URL.

    Accepts bases with or without ``/v1`` and with or without a trailing
    ``/chat/completions``; never double-appends path segments.
    """
    base = _normalize_base_url(base_url)
    if not base:
        return ""
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


@dataclass(frozen=True)
class Config:
    pocketbase_url: str
    pocketbase_email: str
    pocketbase_password: str
    pocketbase_service_email: str
    pocketbase_service_password: str

    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_enabled: bool
    llm_connect_timeout: float
    llm_request_timeout: float
    llm_max_attempts: int

    gmail_credentials: Path
    gmail_token: Path
    gmail_query: str
    gmail_scopes: tuple[str, ...]

    data_dir: Path
    archive_dir: Path
    archive_raw_email: bool
    archive_attachments: bool
    body_store_chars: int

    review_confidence: float
    max_processing_attempts: int
    log_level: str
    eligibility_config: Path | None = None
    eligibility_rules: EligibilityRules = field(default_factory=EligibilityRules, compare=False)

    problems: tuple[str, ...] = field(default=(), compare=False)

    @classmethod
    def load(cls, env: dict[str, str] | None = None, *, strict: bool = True) -> Config:
        load_dotenv(PROJECT_ROOT / ".env", override=False)
        env = dict(os.environ if env is None else env)
        problems: list[str] = []

        service_email = (env.get("PB_SERVICE_EMAIL") or "").strip()
        service_password = env.get("PB_SERVICE_PASSWORD") or ""
        llm_enabled = _bool(env.get("ARCHIVIST_LLM_ENABLED"), True)

        required = ["PB_URL"]
        if service_email and service_password:
            # Least-privilege runtime: superuser credentials are not required.
            pass
        elif service_email or service_password:
            problems.append("PB_SERVICE_EMAIL and PB_SERVICE_PASSWORD must be set together")
        else:
            required.extend(["PB_AUTH_EMAIL", "PB_PASSWORD"])
        if llm_enabled:
            required.extend(["LLM_VPS_URL", "FREELLMAPI_API_KEY"])
        for name in required:
            if not (env.get(name) or "").strip():
                problems.append(f"{name} is not set")

        llm_model = (env.get("ARCHIVIST_LLM_MODEL") or "auto:fastest").strip()
        if llm_model != "auto:fastest":
            problems.append("ARCHIVIST_LLM_MODEL must be 'auto:fastest'")

        scopes = tuple(
            s.strip()
            for s in (env.get("GMAIL_SCOPES") or "https://www.googleapis.com/auth/gmail.readonly").split(",")
            if s.strip()
        )

        eligibility_config = _optional_path(env.get("ARCHIVIST_ELIGIBILITY_CONFIG"))
        try:
            eligibility_rules = EligibilityRules.from_config(eligibility_config, env)
        except ConfigError as exc:
            problems.append(str(exc))
            eligibility_rules = EligibilityRules()

        cfg = cls(
            pocketbase_url=(env.get("PB_URL") or "").strip().rstrip("/"),
            pocketbase_email=(env.get("PB_AUTH_EMAIL") or env.get("PB_EMAIL") or "").strip(),
            pocketbase_password=env.get("PB_PASSWORD") or "",
            pocketbase_service_email=(env.get("PB_SERVICE_EMAIL") or "").strip(),
            pocketbase_service_password=env.get("PB_SERVICE_PASSWORD") or "",
            llm_base_url=_normalize_base_url(env.get("LLM_VPS_URL") or ""),
            llm_api_key=env.get("FREELLMAPI_API_KEY") or "",
            llm_model=llm_model,
            llm_enabled=llm_enabled,
            llm_connect_timeout=_float(env.get("ARCHIVIST_LLM_CONNECT_TIMEOUT"), 10.0, minimum=0.1),
            llm_request_timeout=_float(env.get("ARCHIVIST_LLM_REQUEST_TIMEOUT"), 90.0, minimum=1.0),
            llm_max_attempts=_int(env.get("ARCHIVIST_LLM_MAX_ATTEMPTS"), 3, minimum=1),
            gmail_credentials=_path(env.get("ARCHIVIST_GMAIL_CREDENTIALS"), PROJECT_ROOT / "credentials/credentials.json"),
            gmail_token=_path(env.get("ARCHIVIST_GMAIL_TOKEN"), PROJECT_ROOT / "token.json"),
            gmail_query=(env.get("ARCHIVIST_GMAIL_QUERY") or "in:inbox").strip(),
            gmail_scopes=scopes,
            data_dir=_path(env.get("ARCHIVIST_DATA_DIR"), PROJECT_ROOT / "data"),
            archive_dir=_path(env.get("ARCHIVIST_ARCHIVE_DIR"), PROJECT_ROOT / "data/archive"),
            archive_raw_email=_bool(env.get("ARCHIVIST_ARCHIVE_RAW_EMAIL"), False),
            archive_attachments=_bool(env.get("ARCHIVIST_ARCHIVE_ATTACHMENTS"), False),
            body_store_chars=_int(env.get("ARCHIVIST_BODY_STORE_CHARS"), 4000, minimum=0),
            review_confidence=_float(env.get("ARCHIVIST_REVIEW_CONFIDENCE"), 0.55, minimum=0.0),
            max_processing_attempts=_int(env.get("ARCHIVIST_MAX_PROCESSING_ATTEMPTS"), 3, minimum=1),
            log_level=(env.get("ARCHIVIST_LOG_LEVEL") or "INFO").strip().upper(),
            eligibility_config=eligibility_config,
            eligibility_rules=eligibility_rules,
            problems=tuple(problems),
        )
        if strict and cfg.problems:
            raise ConfigError("; ".join(cfg.problems))
        return cfg

    @property
    def llm_url(self) -> str:
        return chat_completions_url(self.llm_base_url)

    @property
    def outbox_dir(self) -> Path:
        return self.data_dir / "outbox"

    @property
    def state_dir(self) -> Path:
        return self.data_dir / "state"

    def ensure_directories(self) -> None:
        for directory in (self.data_dir, self.archive_dir, self.outbox_dir, self.state_dir):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                directory.chmod(0o700)
            except OSError:
                pass

    def redacted_summary(self) -> dict[str, object]:
        """Configuration safe to print: no secrets, no tokens."""
        return {
            "pocketbase_url": self.pocketbase_url,
            "pocketbase_user": self.pocketbase_email,
            "pocketbase_service_account": bool(self.pocketbase_service_email),
            "llm_url": self.llm_url,
            "llm_model": self.llm_model,
            "llm_enabled": self.llm_enabled,
            "gmail_credentials": str(self.gmail_credentials),
            "gmail_token": str(self.gmail_token),
            "gmail_query": self.gmail_query,
            "archive_dir": str(self.archive_dir),
            "archive_raw_email": self.archive_raw_email,
            "archive_attachments": self.archive_attachments,
            "data_dir": str(self.data_dir),
            "eligibility_config": str(self.eligibility_config) if self.eligibility_config else "",
        }
