"""Platform-neutral OneBot v11 DTOs and the public QQ gateway protocol.

The module only describes the protocol boundary.  It does not parse QQ
message segments, read application settings, or invoke ``BotBrain``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

type OneBotMessageIdInput = str | int | None
type OneBotMessageId = str


def normalize_onebot_message_id(value: OneBotMessageIdInput) -> OneBotMessageId | None:
    """Normalize an external OneBot id without depending on ``core``.

    ``bool`` is rejected because it is an ``int`` subclass but is not a valid
    message identifier.  Whitespace-only text is treated as a missing id.
    """

    if value is None:
        return None
    if isinstance(value, bool):
        raise TypeError("OneBot message id cannot be bool")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        normalized = value.strip()
        return normalized or None
    raise TypeError(f"unsupported OneBot message id type: {type(value).__name__}")


@dataclass(frozen=True, slots=True)
class OneBotEvent:
    """An unmodified OneBot event envelope with a derived event type."""

    post_type: str
    event_type: str
    payload: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class OneBotApiResponse:
    """The minimal normalized shape of a OneBot API echo receipt."""

    status: str
    retcode: int | None
    data: Mapping[str, Any]
    echo: OneBotMessageId | None = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> OneBotApiResponse:
        raw_retcode = payload.get("retcode")
        retcode = (
            raw_retcode
            if isinstance(raw_retcode, int) and not isinstance(raw_retcode, bool)
            else None
        )
        raw_echo = payload.get("echo")
        echo = normalize_onebot_message_id(raw_echo) if isinstance(raw_echo, (str, int)) else None
        raw_data = payload.get("data")
        data = dict(raw_data) if isinstance(raw_data, Mapping) else {}
        return cls(
            status=str(payload.get("status") or ""),
            retcode=retcode,
            data=data,
            echo=echo,
        )


class OneBotApiCallStatus(StrEnum):
    """Detailed transport/protocol status for a single OneBot API call."""

    OK = "ok"
    FAILED = "failed"
    DISCONNECTED = "disconnected"
    TIMEOUT = "timeout"


@dataclass(frozen=True, slots=True)
class OneBotApiCallResult:
    """Structured result returned by ``OneBotClient.call_api_detailed()``."""

    status: OneBotApiCallStatus
    payload: Mapping[str, Any] | None = None
    reason: str = ""


class OneBotSendStatus(StrEnum):
    """Three-state send outcome at the OneBot integration boundary."""

    SENT = "sent"
    FAILED = "failed"
    UNCONFIRMED = "unconfirmed"


@dataclass(frozen=True, slots=True)
class OneBotSendOutcome:
    """Structured send result returned by ``NapCatQQGateway.send_message_with_outcome()``."""

    status: OneBotSendStatus
    message_id: OneBotMessageId | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class OneBotMessage:
    """A normalized message DTO returned by the OneBot gateway."""

    message_id: OneBotMessageId
    message_segments: Sequence[Mapping[str, Any]]
    raw_message: str = ""
    sender_nickname: str = ""
    sender_card: str = ""

    def __post_init__(self) -> None:
        normalized = normalize_onebot_message_id(self.message_id)
        object.__setattr__(self, "message_id", normalized or "")


class OneBotTransport(Protocol):
    """The minimal bidirectional transport required by ``OneBotClient``."""

    @property
    def connected(self) -> bool: ...

    async def connect(self) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def send(self, payload: str) -> None: ...

    async def close(self) -> None: ...


type EventHandler = Callable[[OneBotEvent], Awaitable[None]]
type ConnectionStateCallback = Callable[[bool], Any]


class QQGateway(Protocol):
    """Public facade consumed by a QQ adapter.

    QQ-specific message conversion remains above this protocol.  The gateway
    exposes only normalized OneBot values and never exposes a websocket or a
    pending echo future.
    """

    @property
    def is_stopped(self) -> bool: ...

    async def wait_until_connected(self, timeout: float = 15.0) -> bool: ...

    async def stop_accepting(self) -> None: ...

    async def run_forever(
        self,
        on_event: EventHandler,
        *,
        stop_event: asyncio.Event,
    ) -> None: ...

    async def send_message(
        self,
        *,
        target_id: str,
        message: Sequence[Mapping[str, Any]],
        is_private: bool,
        reply_message_id: OneBotMessageIdInput = None,
    ) -> OneBotMessageId | None: ...

    async def fetch_message(
        self,
        message_id: OneBotMessageIdInput,
    ) -> OneBotMessage | None: ...

    async def close(self) -> None: ...
