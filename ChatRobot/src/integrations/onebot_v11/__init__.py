"""OneBot v11 protocol objects and transport-independent client primitives.

This package deliberately contains no core or adapter imports.  It is the
platform protocol boundary used by the NapCat gateway in later phases.
"""

from .client import OneBotClient
from .events import event_from_payload, message_from_payload
from .parser import (
    ParsedGroupEvent,
    ParsedPrivateEvent,
    parse_group_message_event,
    parse_private_message_event,
    parse_segments,
)
from .protocols import (
    EventHandler,
    OneBotApiResponse,
    OneBotEvent,
    OneBotMessage,
    OneBotMessageId,
    OneBotMessageIdInput,
    OneBotTransport,
    QQGateway,
    normalize_onebot_message_id,
)

__all__ = [
    "EventHandler",
    "OneBotApiResponse",
    "OneBotClient",
    "OneBotEvent",
    "OneBotMessage",
    "OneBotMessageId",
    "OneBotMessageIdInput",
    "OneBotTransport",
    "ParsedGroupEvent",
    "ParsedPrivateEvent",
    "QQGateway",
    "event_from_payload",
    "message_from_payload",
    "normalize_onebot_message_id",
    "parse_group_message_event",
    "parse_private_message_event",
    "parse_segments",
]
