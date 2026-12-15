"""Application exception hierarchy.

Every operational failure the CLI reports intentionally derives from
:class:`ArchivistError`, so commands can map errors to exit codes without
catching arbitrary exceptions.
"""

from __future__ import annotations


class ArchivistError(Exception):
    """Base class for expected application failures."""

    exit_code = 1


class ConfigError(ArchivistError):
    """Missing or invalid configuration."""

    exit_code = 2


class GmailError(ArchivistError):
    """Gmail authentication, transport, or API failure."""


class ArchiveError(ArchivistError):
    """Local archive write/read failure."""


class LLMError(ArchivistError):
    """LLM transport, authentication, or provider failure."""


class LLMUnavailable(LLMError):
    """LLM cannot be reached or is disabled; callers should fall back."""


class InvalidLLMOutput(LLMError):
    """The provider responded but the payload could not be validated."""


class PocketBaseError(ArchivistError):
    """PocketBase transport, authentication, or API failure."""

    def __init__(self, message: str, *, kind: str = "api", status: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status


class PocketBaseUnavailable(PocketBaseError):
    """PocketBase could not be reached."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message, kind="network", status=status)


class SchemaError(PocketBaseError):
    """A required collection or field is missing or incompatible."""

    def __init__(self, message: str):
        super().__init__(message, kind="schema")


class SyncLocked(ArchivistError):
    """Another synchronization run holds the mailbox lock."""

    exit_code = 3
