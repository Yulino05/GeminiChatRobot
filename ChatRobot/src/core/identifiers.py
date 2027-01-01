"""跨平台统一命名空间标识符工具（SessionId 与 UserId 规范化、校验与会话类型解析）。

职责与边界：
- 统一生成、规范化并校验四类标准会话命名空间与用户命名空间：
  - 群聊/频道会话：`{platform}:group:{raw_id}`（兼容 `room`、`channel` 别名归并为 `group`）
  - 私聊会话：    `{platform}:dm:{raw_id}`
  - 内容消费会话：`{platform}:feed:{feed_name}`（`feed_name` 限 `[A-Za-z0-9_-]{1,64}`，禁含 `:`）
  - 公域评论线程：`{platform}:thread:{opaque_key}`（`opaque_key` 限 `[A-Za-z0-9_-]{1,64}`，禁含 `:`）
  - 用户身份 ID： `{platform}:user:{raw_id}`
- 向下兼容旧版纯数字配置、二段式输入与历史正负整数 ID；
- 不负责 `opaque_key` 与平台原生线程 ID（如 B 站 `oid`/`rpid`）的映射存储（由各平台适配器维护）；
- 对外入口：`DESKTOP_PLATFORM`、`DESKTOP_OWNER_SESSION_ID`、`DESKTOP_OWNER_USER_ID`、
  `DESKTOP_SELF_USER_ID`、`SessionKind`、`get_session_kind`、`make_session_id`、
  `make_feed_session_id`、`make_thread_session_id`、`normalize_session_id`、`make_user_id`、
  `normalize_user_id`、`make_dm_session_id_for_user`、`is_private_session_id`、
  `extract_platform`、`extract_raw_id`、`is_owner_dm`、`normalize_external_message_id`。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from enum import StrEnum

from platform_constants import DEFAULT_IM_PLATFORM

DEFAULT_PLATFORM: str = DEFAULT_IM_PLATFORM
DESKTOP_PLATFORM: str = "desktop"

SessionId = str
UserId = str
ExternalMessageIdInput = str | int | None
ExternalMessageId = str

DESKTOP_OWNER_SESSION_ID: SessionId = f"{DESKTOP_PLATFORM}:dm:owner"
DESKTOP_OWNER_USER_ID: UserId = f"{DESKTOP_PLATFORM}:user:owner"
DESKTOP_SELF_USER_ID: UserId = f"{DESKTOP_PLATFORM}:user:self"

_GROUP_KIND_ALIASES: frozenset[str] = frozenset({"group", "room", "channel"})
_STRICT_SESSION_KINDS: frozenset[str] = frozenset({"feed", "thread"})
_ALL_KNOWN_SESSION_KINDS: frozenset[str] = (
    _GROUP_KIND_ALIASES | _STRICT_SESSION_KINDS | frozenset({"dm"})
)
_NON_PLATFORM_PREFIXES: frozenset[str] = _ALL_KNOWN_SESSION_KINDS | frozenset({"user"})

_PLATFORM_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_FEED_OR_THREAD_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class SessionKind(StrEnum):
    """统一命名空间会话类型枚举。"""

    GROUP = "group"
    DM = "dm"
    FEED = "feed"
    THREAD = "thread"


def normalize_external_message_id(value: ExternalMessageIdInput) -> ExternalMessageId | None:
    """Normalize a platform message identifier at the storage boundary.

    ``bool`` is rejected explicitly because it is an ``int`` subclass but is
    never a valid platform message identifier.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise TypeError("boolean values are not valid external message IDs")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    raise TypeError(f"unsupported external message ID type: {type(value).__name__}")


def _clean_platform(platform: str | None) -> str:
    cleaned = (platform or DEFAULT_PLATFORM).strip().lower()
    return cleaned or DEFAULT_PLATFORM


def _validate_strict_platform(raw_platform: str) -> str:
    cleaned = raw_platform.strip().lower()
    if not cleaned or not _PLATFORM_TOKEN_RE.fullmatch(cleaned):
        raise ValueError(f"非法的会话平台前缀: {raw_platform!r}")
    return cleaned


def _validate_feed_or_thread_key(kind: str, raw_key: str) -> str:
    if ":" in raw_key or not _FEED_OR_THREAD_KEY_RE.fullmatch(raw_key):
        raise ValueError(
            f"非法的 {kind} 标识符 {raw_key!r}（仅允许 [A-Za-z0-9_-]，长度 1-64，且不得包含 ':'）"
        )
    return raw_key


def _normalize_three_part_session(raw_platform: str, raw_kind: str, raw_tail: str) -> SessionId:
    kind_lower = raw_kind.strip().lower()
    if kind_lower in _STRICT_SESSION_KINDS:
        plat = _validate_strict_platform(raw_platform)
        valid_key = _validate_feed_or_thread_key(kind_lower, raw_tail)
        return f"{plat}:{kind_lower}:{valid_key}"

    plat_clean = raw_platform.strip()
    tail_clean = raw_tail.strip()
    if kind_lower == "dm":
        if not plat_clean or not tail_clean:
            raise ValueError(f"非法的 dm 会话 ID: '{raw_platform}:{raw_kind}:{raw_tail}'")
        return f"{_clean_platform(plat_clean)}:dm:{tail_clean}"

    if kind_lower in _GROUP_KIND_ALIASES:
        if not plat_clean or not tail_clean:
            raise ValueError(f"非法的 group 会话 ID: '{raw_platform}:{raw_kind}:{raw_tail}'")
        return f"{_clean_platform(plat_clean)}:group:{tail_clean}"

    raise ValueError(
        f"不支持的三段式会话类型 {raw_kind!r}（仅支持 group/dm/feed/thread 及别名 room/channel）"
    )


def make_feed_session_id(platform: str, feed_name: str) -> SessionId:
    """构造内容消费会话 ID（`{platform}:feed:{feed_name}`）。"""
    plat = _validate_strict_platform(platform)
    key = _validate_feed_or_thread_key(SessionKind.FEED.value, str(feed_name))
    return f"{plat}:feed:{key}"


def make_thread_session_id(platform: str, opaque_key: str) -> SessionId:
    """构造公域评论线程会话 ID（`{platform}:thread:{opaque_key}`）。"""
    plat = _validate_strict_platform(platform)
    key = _validate_feed_or_thread_key(SessionKind.THREAD.value, str(opaque_key))
    return f"{plat}:thread:{key}"


def make_session_id(
    platform: str,
    raw_id: str | int,
    *,
    is_private: bool = False,
) -> SessionId:
    """构造标准带平台命名空间的会话 ID（对已是三段式的标准会话 ID 保持幂等）。"""
    if isinstance(raw_id, bool):
        raise TypeError("boolean values are not valid session IDs")
    plat = _clean_platform(platform)
    text = str(raw_id).strip()
    if ":" in text:
        raw_parts = text.split(":", 2)
        if len(raw_parts) == 3:
            return _normalize_three_part_session(raw_parts[0], raw_parts[1], raw_parts[2])
        parts = [p.strip() for p in raw_parts]
        if len(parts) == 2 and parts[0] and parts[1]:
            kind = "dm" if is_private else "group"
            return f"{_clean_platform(parts[0])}:{kind}:{parts[1]}"
    if text.startswith("-") and text[1:].isdigit():
        return f"{plat}:dm:{text[1:]}"
    kind = "dm" if is_private else "group"
    return f"{plat}:{kind}:{text}"


def normalize_session_id(
    value: str | int,
    *,
    default_platform: str = DEFAULT_PLATFORM,
    is_private: bool | None = None,
) -> SessionId:
    """将任意输入（已带命名空间字符串、纯数字或旧版正负整数）规范化为标准 SessionId。"""
    if isinstance(value, bool):
        raise TypeError("boolean values are not valid session IDs")
    plat = _clean_platform(default_platform)
    if isinstance(value, int):
        if value < 0:
            return f"{plat}:dm:{abs(value)}"
        kind = "dm" if is_private else "group"
        return f"{plat}:{kind}:{value}"

    text = str(value).strip()
    if not text:
        return ""
    if ":" in text:
        raw_parts = text.split(":", 2)
        if len(raw_parts) == 3:
            return _normalize_three_part_session(raw_parts[0], raw_parts[1], raw_parts[2])
        parts = [p.strip() for p in raw_parts]
        if len(parts) == 2 and parts[0] and parts[1]:
            if parts[0].lower() in {"group", "dm"}:
                return f"{plat}:{parts[0].lower()}:{parts[1]}"
            kind = "dm" if is_private else "group"
            return f"{_clean_platform(parts[0])}:{kind}:{parts[1]}"

    if text.startswith("-") and text[1:].isdigit():
        return f"{plat}:dm:{text[1:]}"
    kind = "dm" if is_private else "group"
    return f"{plat}:{kind}:{text}"


def get_session_kind(session_id: str | int) -> SessionKind:
    """查询会话 ID 所属的标准会话类型枚举（`GROUP` / `DM` / `FEED` / `THREAD`）。"""
    norm = normalize_session_id(session_id)
    if not norm:
        raise ValueError("session_id 不能为空")
    parts = norm.split(":", 2)
    return SessionKind(parts[1])


def make_user_id(platform: str, raw_id: str | int) -> UserId:
    """构造标准带平台命名空间的用户 ID（如 `qq:user:20001`）。"""
    plat = _clean_platform(platform)
    text = str(raw_id).strip().lstrip("@")
    if ":" in text:
        parts = [p.strip() for p in text.split(":", 2)]
        if len(parts) == 3 and parts[0] and parts[2]:
            return f"{_clean_platform(parts[0])}:user:{parts[2]}"
        if len(parts) == 2 and parts[0] and parts[1]:
            if parts[0].lower() == "user":
                return f"{plat}:user:{parts[1]}"
            return f"{_clean_platform(parts[0])}:user:{parts[1]}"
    if text.startswith("-") and text[1:].isdigit():
        text = text[1:]
    return f"{plat}:user:{text}"


def normalize_user_id(
    value: str | int,
    *,
    default_platform: str = DEFAULT_PLATFORM,
) -> UserId:
    """将纯数字、二段式 `qq:12345` 或三段式 `qq:user:12345` 统一规范化为标准 UserId。"""
    text = str(value).strip().lstrip("@")
    if not text:
        return ""
    return make_user_id(default_platform, text)


def make_dm_session_id_for_user(
    user_id: str | int,
    *,
    default_platform: str = DEFAULT_PLATFORM,
) -> SessionId:
    """根据用户 ID 推导其对应的一对一私聊会话 ID（如 `qq:user:12345` -> `qq:dm:12345`）。"""
    norm_uid = normalize_user_id(user_id, default_platform=default_platform)
    plat = extract_platform(norm_uid, default=default_platform)
    raw = extract_raw_id(norm_uid)
    return f"{plat}:dm:{raw}"


def is_private_session_id(session_id: str | int) -> bool:
    """判断会话 ID 是否为私聊（`dm`）会话；`group`、`feed`、`thread` 均返回 `False`。"""
    if isinstance(session_id, bool):
        raise TypeError("boolean values are not valid session IDs")
    if isinstance(session_id, int):
        return session_id < 0
    if not str(session_id).strip():
        return False
    return get_session_kind(session_id) is SessionKind.DM


def extract_platform(namespaced_id: str | int, default: str = DEFAULT_PLATFORM) -> str:
    """从命名空间 ID 中提取平台名（如 `bilibili:thread:t_abc` -> `bilibili`）。"""
    if isinstance(namespaced_id, int):
        return _clean_platform(default)
    text = str(namespaced_id).strip()
    if ":" in text:
        first = text.split(":", 1)[0].strip().lower()
        if first and first not in _NON_PLATFORM_PREFIXES:
            return first
    return _clean_platform(default)


def extract_raw_id(namespaced_id: str | int) -> str:
    """提取去除平台与类型前缀后的尾部标识字符串（如 `bilibili:thread:t_abc` -> `t_abc`）。"""
    if isinstance(namespaced_id, int):
        return str(abs(namespaced_id))
    text = str(namespaced_id).strip()
    if ":" in text:
        return text.rsplit(":", 1)[-1].strip()
    if text.startswith("-") and text[1:].isdigit():
        return text[1:]
    return text


def is_owner_dm(
    session_id: str | int,
    owner_users: Iterable[UserId | int],
    *,
    default_platform: str = DEFAULT_PLATFORM,
) -> bool:
    """判断给定会话是否为任一主人的同平台一对一私聊会话。"""
    if not is_private_session_id(session_id):
        return False
    norm_session = normalize_session_id(
        session_id, default_platform=default_platform, is_private=True
    )
    parts = norm_session.split(":", 2)
    if len(parts) != 3 or parts[1] != "dm" or not parts[2]:
        return False
    expected_user: UserId = f"{parts[0]}:user:{parts[2]}"
    normalized_owners = {
        normalize_user_id(owner, default_platform=default_platform)
        for owner in owner_users
        if str(owner).strip()
    }
    return expected_user in normalized_owners
