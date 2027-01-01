"""Platform-neutral video source protocols.

This is the single definition site for the video skill boundary. Platform
adapters map their DTOs to these immutable values before they cross layers.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from skills.video_watcher.models import VideoReport


@dataclass(frozen=True)
class SourceVideoRef:
    source_platform: str
    source_id: str
    source_url: str = ""


@dataclass(frozen=True)
class SourceVideo:
    ref: SourceVideoRef
    title: str
    author: str
    description: str = ""
    duration_sec: int = 0
    source_url: str = ""


@dataclass(frozen=True)
class SourceComment:
    author: str
    content: str
    likes: int = 0


@dataclass(frozen=True)
class SourceSearchItem:
    ref: SourceVideoRef
    title: str
    author: str
    description: str = ""
    duration_sec: int = 0

    @property
    def source_url(self) -> str:
        return self.ref.source_url


SummaryCaller = Callable[[str, Mapping[str, Any], Sequence[Any]], Awaitable[Any]]


class VideoSourceClient(Protocol):
    async def resolve(self, text: str) -> list[SourceVideoRef]: ...
    async def search(
        self, query: str, *, limit: int = 5, page: int = 1
    ) -> list[SourceSearchItem]: ...
    async def get_video(self, ref: SourceVideoRef) -> SourceVideo: ...
    async def get_subtitles(self, ref: SourceVideoRef, *, max_chars: int = 4000) -> list[str]: ...
    async def get_comments(
        self, ref: SourceVideoRef, *, limit: int = 20
    ) -> list[SourceComment]: ...
    async def aclose(self) -> None: ...


class VideoReportReader(Protocol):
    async def read_video(
        self,
        ref: SourceVideoRef | str,
        *,
        source_url: str = "",
        record_timeline: bool = True,
    ) -> VideoReport: ...


class BrowseStatus(StrEnum):
    SUCCESS = "success"
    EMPTY = "empty"
    FAILED = "failed"
    BUDGET_BLOCKED = "budget_blocked"


@dataclass(frozen=True)
class BrowseOutcome:
    status: BrowseStatus
    report: VideoReport | None = None
    error_category: str = ""
    retry_after_seconds: int = 0


__all__ = [
    "BrowseOutcome",
    "BrowseStatus",
    "SourceComment",
    "SourceSearchItem",
    "SourceVideo",
    "SourceVideoRef",
    "SummaryCaller",
    "VideoReportReader",
    "VideoSourceClient",
]
