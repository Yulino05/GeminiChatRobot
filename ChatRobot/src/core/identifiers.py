"""跨平台统一命名空间标识符工具（SessionId 与 UserId 规范化与解析）。

标准格式：
- 群聊/频道会话 ID：`{platform}:group:{raw_id}`（例如 `qq:group:100001`、`bilibili:group:90001`）
- 私聊会话 ID：    `{platform}:dm:{raw_id}`（例如 `qq:dm:12345`）
- 用户身份 ID：    `{platform}:user:{raw_id}`（例如 `qq:user:20001`）

同时向下兼容旧版纯数字配置与历史整型 ID（正整数视为默认平台群号，负整数视为默认平台私聊）。
"""

from __future__ import annotations

from collections.abc import Iterable

DEFAULT_PLATFORM: str = "qq"

SessionId = str
UserId = str
ExternalMessageIdInput = str | int | None
ExternalMessageId = str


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


def make_session_id(
    platform: str,
    raw_id: str | int,
    *,
    is_private: bool = False,
) -> SessionId:
    """构造标准带平台命名空间的会话 ID（如 `qq:group:100001` 或 `qq:dm:12345`）。"""
    plat = _clean_platform(platform)
    text = str(raw_id).strip()
    if ":" in text:
        parts = [p.strip() for p in text.split(":", 2)]
        if len(parts) == 3 and parts[1] in {"group", "dm", "room", "channel"}:
            kind = "dm" if parts[1] == "dm" else "group"
            return f"{_clean_platform(parts[0])}:{kind}:{parts[2]}"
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
        parts = [p.strip() for p in text.split(":", 2)]
        if len(parts) == 3 and parts[0] and parts[2]:
            kind = "dm" if parts[1].lower() == "dm" else "group"
            return f"{_clean_platform(parts[0])}:{kind}:{parts[2]}"
        if len(parts) == 2 and parts[0] and parts[1]:
            if parts[0].lower() in {"group", "dm"}:
                return f"{plat}:{parts[0].lower()}:{parts[1]}"
            kind = "dm" if is_private else "group"
            return f"{_clean_platform(parts[0])}:{kind}:{parts[1]}"

    if text.startswith("-") and text[1:].isdigit():
        return f"{plat}:dm:{text[1:]}"
    kind = "dm" if is_private else "group"
    return f"{plat}:{kind}:{text}"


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
    """判断会话 ID 是否为私聊会话。"""
    if isinstance(session_id, int):
        return session_id < 0
    norm = normalize_session_id(session_id)
    parts = norm.split(":", 2)
    return len(parts) >= 2 and parts[1] == "dm"


def extract_platform(namespaced_id: str | int, default: str = DEFAULT_PLATFORM) -> str:
    """从命名空间 ID 中提取平台名（如 `qq:group:100001` -> `qq`）。"""
    if isinstance(namespaced_id, int):
        return _clean_platform(default)
    text = str(namespaced_id).strip()
    if ":" in text:
        first = text.split(":", 1)[0].strip().lower()
        if first and first not in {"group", "dm", "user"}:
            return first
    return _clean_platform(default)


def extract_raw_id(namespaced_id: str | int) -> str:
    """提取去除平台与类型前缀后的平台原生 ID 字符串（如 `qq:group:100001` -> `100001`）。"""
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
    norm_session = normalize_session_id(session_id, default_platform=default_platform, is_private=True)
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
