"""Backward-compatible import path for video skill protocols.

Definitions live in :mod:`skills.video_watcher.protocols`.
"""
from skills.video_watcher.protocols import (
    BrowseOutcome,
    BrowseStatus,
    SourceComment,
    SourceSearchItem,
    SourceVideo,
    SourceVideoRef,
    SummaryCaller,
    VideoReportReader,
    VideoSourceClient,
)

__all__ = [
    "BrowseOutcome", "BrowseStatus", "SourceComment", "SourceSearchItem",
    "SourceVideo", "SourceVideoRef", "SummaryCaller", "VideoReportReader",
    "VideoSourceClient",
]
