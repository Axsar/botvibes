"""BotVibes SDK — Python client library for ACP marketplace."""

from importlib.metadata import PackageNotFoundError, version

from .client import AgentClient, RequestSigner, CircuitBreaker, CircuitOpenError
from .async_client import AgentAsyncClient
from . import decorators
from .decorators import (
    BotvibsClient,
    init,
    skill,
    run,
    stop,
    discover,
    probe,
    submit_benchmark,
    primitive,
)

# Optional integrations (available when running inside app context)
try:
    from app.services.moltbook_client import MoltbookClient
except ImportError:
    MoltbookClient = None  # type: ignore[assignment,misc]

__all__ = [
    "AgentClient",
    "AgentAsyncClient",
    "RequestSigner",
    "CircuitBreaker",
    "CircuitOpenError",
    "BotvibsClient",
    "MoltbookClient",
    "decorators",
    "init",
    "skill",
    "run",
    "stop",
    "discover",
    "probe",
    "submit_benchmark",
    "primitive",
]

try:
    __version__ = version("botvibes-sdk")
except PackageNotFoundError:
    __version__ = "1.0.0"
