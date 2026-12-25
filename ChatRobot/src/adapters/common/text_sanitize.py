"""跨平台通用回复文本清洗：剥离 Markdown、过滤外链与敏感文本、按上限截断（100% 平台无关）。"""

from __future__ import annotations

import re

_MD_FENCE_RE = re.compile(r"```[^\n]*\n?(.*?)```", re.DOTALL)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*|__([^_]+)__")
_MD_ITALIC_RE = re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)")
_MD_CODE_RE = re.compile(r"`([^`]+)`")
_MD_HEADING_RE = re.compile(r"(?m)^\s*#{1,6}\s+")
_MD_QUOTE_RE = re.compile(r"(?m)^\s*>\s?")
_URL_RE = re.compile(
    r"(?:https?://\S+|www\.\S+|(?:[a-zA-Z0-9-]+\.)+(?:com|cn|net|org|tv|me|io|gg|cc|xyz)/\S*)",
    re.IGNORECASE,
)
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


def sanitize_reply_text(
    text: str,
    *,
    max_chars: int = 180,
    strip_urls: bool = True,
    single_line: bool = False,
) -> str:
    """面向 `supports_markdown=False` 平台的回复清洗函数。

    步骤：剥离常见 Markdown → 可选移除外链 URL → 折叠多余空白 → 按 `max_chars` 硬截断。
    """
    out = (text or "").replace("\r\n", "\n")
    out = _MD_FENCE_RE.sub(r"\1", out)
    out = _MD_LINK_RE.sub(r"\1", out)
    out = _MD_BOLD_RE.sub(lambda m: m.group(1) or m.group(2) or "", out)
    out = _MD_ITALIC_RE.sub(r"\1", out)
    out = _MD_CODE_RE.sub(r"\1", out)
    out = _MD_HEADING_RE.sub("", out)
    out = _MD_QUOTE_RE.sub("", out)

    if strip_urls:
        out = _URL_RE.sub("", out)

    if single_line:
        out = re.sub(r"\s+", " ", out).strip()
    else:
        out = _MULTI_SPACE_RE.sub(" ", out)
        out = _MULTI_NEWLINE_RE.sub("\n\n", out)
        out = "\n".join(line.strip() for line in out.splitlines()).strip()

    limit = max(1, int(max_chars))
    if len(out) > limit:
        if limit == 1:
            return out[:1]
        return out[: limit - 1].rstrip() + "…"
    return out
