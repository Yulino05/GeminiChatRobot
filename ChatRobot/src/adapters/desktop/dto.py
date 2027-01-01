"""独立桌面陪伴桥接跨端只读脱敏 DTO、微状态纯投影与入站事件校验契约。

职责与边界：
- 仅依赖 Python 标准库，严禁导入 `core.brain`、业务 SQLite 或任何平台 SDK；
- 冻结 `protocol_version = 1` 跨端只读快照与交互结果模型：`DesktopMicroState`、
  `DesktopAffectItemView`、`DesktopAffectView`、`DesktopStateSnapshot`、
  `DesktopMemoryCandidateView`、`DesktopTouchEvent`、`DesktopFeedResult`、
  `DesktopDoctorCheckView`、`DesktopDoctorSummary`；
- 提供统一脱敏函数 `sanitize_desktop_text()` / `sanitize_desktop_payload()`，
  强制剔除 Bearer Token、API Key、Cookie/`SESSDATA`、Windows/POSIX 宿主绝对路径与内部提示词键；
- 提供纯函数 `derive_desktop_micro_state()` 与 `resolve_food_action_hint()`，
  仅做只读派生，零反向写回、零前缀缓存污染。
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

DESKTOP_PROTOCOL_VERSION: int = 1
DESKTOP_MAX_CHAT_TEXT_CHARS: int = 2000
DESKTOP_MAX_WS_PAYLOAD_BYTES: int = 65536
DESKTOP_WS_CLIENT_QUEUE_MAXLEN: int = 64

DESKTOP_VALID_TOUCH_ZONES: frozenset[str] = frozenset({"head", "cheek", "body"})
DESKTOP_VALID_TOUCH_GESTURES: frozenset[str] = frozenset({"tap", "double_tap", "stroke"})
DESKTOP_VALID_ENERGY_BANDS: frozenset[str] = frozenset({"high", "normal", "low", "sleeping"})
DESKTOP_VALID_BACKGROUND_GLINTS: frozenset[str] = frozenset(
    {"none", "thinking", "tool", "note", "coding", "result", "approval"}
)
DESKTOP_VALID_AFFECT_FLAVORS: frozenset[str] = frozenset(
    {
        "joy_smug",
        "warm_cozy",
        "flustered",
        "excited",
        "hurt_chain",
        "angry",
        "worried",
        "down_guilty",
    }
)
DESKTOP_VALID_POLARITIES: frozenset[str] = frozenset({"neutral", "positive", "negative", "mixed"})
DESKTOP_VALID_TARGET_SCOPES: frozenset[str] = frozenset({"owner", "external"})
DESKTOP_VALID_MEMORY_SOURCE_KINDS: frozenset[str] = frozenset(
    {"user_explicit", "inferred", "summary", "external_media"}
)
DESKTOP_VALID_CONFLICT_STATUSES: frozenset[str] = frozenset(
    {"none", "potential_conflict", "superseded"}
)
DESKTOP_VALID_DOCTOR_STATUSES: frozenset[str] = frozenset({"PASS", "WARN", "FAIL", "SKIPPED"})

_CONTROL_WS_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f]+")
_SAFE_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_KEY_SEP_RE = re.compile(r"[^a-z0-9]+")
_STRICT_INT_STR_RE = re.compile(r"^[+-]?\d+$")

_SENSITIVE_KV_RE = re.compile(
    r"(?i)\b(cookie|set-cookie|authorization|api[_-]?key|gemini_api_key|"
    r"openai_compat_api_key|napcat_access_token|desktop_bridge_token|"
    r"access[_-]?token|refresh[_-]?token|sessdata|bili_jct|dedeuserid|"
    r"dede_user_id|buvid3|w_rid|img_key|sub_key|mixin_key|secret|password|token)"
    r"\s*([:=])\s*(?:Bearer\s+)?[^\s;,\"')\]}]+"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\bBearer\s+\S+")
_API_KEY_LITERAL_RE = re.compile(
    r"\b(?:AIza[0-9A-Za-z_-]{16,}|sk-[0-9A-Za-z_-]{16,}|ghp_[0-9A-Za-z]{20,}|xox[baprs]-[0-9A-Za-z-]{10,})\b"
)
_WINDOWS_UNC_PATH_RE = re.compile(r"\\\\[A-Za-z0-9_.-]+\\[^\s\"'`,;)\]}]+")
_WINDOWS_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'`,;)\]}]*")
_POSIX_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.:-])/(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]*")
_POSIX_SINGLE_ROOT_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.:-])/(?:[A-Za-z_][A-Za-z0-9_.-]*)(?=$|[\s\"'`,;)\]}])"
)

_SENSITIVE_MAPPING_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "auth_token",
        "bearer",
        "bearer_token",
        "access_token",
        "refresh_token",
        "napcat_access_token",
        "desktop_bridge_token",
        "authorization",
        "api_key",
        "x_api_key",
        "gemini_api_key",
        "openai_compat_api_key",
        "cookie",
        "set_cookie",
        "sessdata",
        "bili_jct",
        "dedeuserid",
        "dede_user_id",
        "buvid3",
        "w_rid",
        "img_key",
        "sub_key",
        "mixin_key",
        "secret",
        "password",
    }
)
_FORBIDDEN_MAPPING_KEYS: frozenset[str] = frozenset(
    {
        "fixed_system_prefix",
        "system_prompt",
        "system_instruction",
        "raw_prompt",
        "inner_thought_hint",
        "env_path",
        "db_path",
        "memory_db_path",
        "knowledge_db_path",
        "id_snapshot_path",
        "credentials_path",
        "bili_credentials_path",
        "discovery_path",
        "file_path",
        "local_path",
        "host_path",
    }
)

_BACKGROUND_GLINT_POSE_MAP: Mapping[str, str] = MappingProxyType(
    {
        "thinking": "work_think",
        "tool": "work_tool",
        "note": "act_note",
        "coding": "act_code",
        "result": "work_result",
    }
)
_FLAVOR_POSE_MAP: Mapping[str, str] = MappingProxyType(
    {
        "joy_smug": "click_happy",
        "warm_cozy": "play_pet_cat",
        "flustered": "click_shy",
        "excited": "act_spin",
        "hurt_chain": "bal_frown",
        "angry": "play_gamer_rage",
        "worried": "work_wait",
        "down_guilty": "bal_zero",
    }
)
_FOOD_KEYWORD_ACTION_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("早餐", "早饭", "三明治", "豆浆", "油条", "面包", "包子", "牛奶"), "eat_breakfast"),
    (("午餐", "午饭", "便当", "盖饭", "套餐"), "eat_lunch"),
    (("晚餐", "晚饭", "夜宵", "烤肉", "烧烤"), "eat_dinner"),
    (("火锅", "麻辣烫", "冒菜", "串串", "寿喜烧"), "eat_hotpot"),
    (("冰淇淋", "雪糕", "冰激凌", "圣代", "冰沙", "刨冰"), "eat_icecream"),
    (("面", "拉面", "泡面", "意面", "乌冬", "粉", "米线"), "eat_noodles"),
    (("米饭", "炒饭", "饭团", "寿司", "粥", "丼"), "eat_rice"),
    (("螃蟹", "大闸蟹", "蟹", "海鲜", "小龙虾", "虾"), "eat_crab"),
    (("糖葫芦", "冰糖葫芦", "串糖"), "eat_tanghulu"),
    (("西瓜", "瓜"), "eat_watermelon"),
    (("小鱼干", "猫条", "猫粮", "token", "算力", "芯片"), "eat_token"),
)


def _finite_float(value: Any, *, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return parsed if math.isfinite(parsed) else default


def _strict_int(value: Any, *, field_name: str) -> int:
    """严格解析整数：拒绝 bool、float、小数字符串与非法/溢出对象，统一抛出 ValueError。"""
    if isinstance(value, bool):
        raise ValueError(f"{field_name} 不能为布尔值")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        raise ValueError(f"{field_name} 必须为整数，不能为浮点数: {value!r}")
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or not _STRICT_INT_STR_RE.fullmatch(cleaned):
            raise ValueError(f"{field_name} 不是有效整数: {value!r}")
        try:
            return int(cleaned, 10)
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"{field_name} 整数解析失败: {value!r}") from exc
    raise ValueError(f"{field_name} 必须为整数，收到 {type(value).__name__}")


def _safe_bool(value: Any, *, default: bool = False) -> bool:
    """安全解析布尔值：避免将字符串 `'false'` / `'0'` 误判为 True。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return default
        return value != 0
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in {"1", "true", "yes", "on"}:
            return True
        if cleaned in {"0", "false", "no", "off", ""}:
            return False
        return default
    return default


def _non_negative_int(value: Any, *, default: int = 0) -> int:
    if isinstance(value, bool):
        raise ValueError("整数字段不能为布尔值")
    try:
        parsed = _strict_int(value, field_name="int_field")
    except ValueError:
        return default
    return max(0, parsed)


def _safe_non_negative_int(value: Any, *, default: int = 0) -> int:
    """宽容非负整数解析：绝不抛出异常，布尔/浮点/非法值均安全回退默认值。"""
    try:
        parsed = _strict_int(value, field_name="int_field")
    except ValueError:
        return default
    return max(0, parsed)


def _extract_positive_int_ids(raw: Any, *, max_items: int = 8) -> tuple[int, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return ()
    seen: set[int] = set()
    result: list[int] = []
    for item in raw:
        try:
            val = _strict_int(item, field_name="conflict_target_id")
        except ValueError:
            continue
        if val > 0 and val not in seen:
            seen.add(val)
            result.append(val)
            if len(result) >= max_items:
                break
    return tuple(result)


def sanitize_desktop_text(text: str, *, max_chars: int = 512) -> str:
    """脱敏桌面桥接外发文本，屏蔽控制字符、Bearer 令牌、API Key、Cookie/SESSDATA 与宿主绝对路径。"""
    if not text:
        return ""
    cleaned = _CONTROL_WS_RE.sub(" ", str(text)).strip()
    if not cleaned:
        return ""
    cleaned = _BEARER_TOKEN_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _SENSITIVE_KV_RE.sub(r"\1\2[REDACTED]", cleaned)
    cleaned = _API_KEY_LITERAL_RE.sub("[SECRET_REDACTED]", cleaned)
    cleaned = _WINDOWS_UNC_PATH_RE.sub("[PATH_REDACTED]", cleaned)
    cleaned = _WINDOWS_DRIVE_PATH_RE.sub("[PATH_REDACTED]", cleaned)
    cleaned = _POSIX_ABS_PATH_RE.sub("[PATH_REDACTED]", cleaned)
    cleaned = _POSIX_SINGLE_ROOT_PATH_RE.sub("[PATH_REDACTED]", cleaned)
    limit = max(1, int(max_chars))
    return cleaned[:limit].strip()


def sanitize_desktop_payload(
    payload: Any,
    *,
    max_depth: int = 6,
    max_str_chars: int = 512,
    max_items: int = 64,
) -> Any:
    """递归脱敏任意跨端 JSON 载荷，剥离内部提示词/路径键并抹除敏感凭据与非有限浮点。"""
    if max_depth <= 0:
        return "[TRUNCATED]"
    if payload is None or isinstance(payload, bool):
        return payload
    if isinstance(payload, int):
        return payload
    if isinstance(payload, float):
        return payload if math.isfinite(payload) else 0.0
    if isinstance(payload, str):
        return sanitize_desktop_text(payload, max_chars=max_str_chars)
    if isinstance(payload, Mapping):
        sanitized_map: dict[str, Any] = {}
        count = 0
        for raw_key, raw_val in payload.items():
            if count >= max_items:
                break
            key = sanitize_desktop_text(str(raw_key), max_chars=96)
            if not key:
                continue
            key_norm = _KEY_SEP_RE.sub("_", key.lower()).strip("_")
            if key_norm in _FORBIDDEN_MAPPING_KEYS:
                continue
            count += 1
            if key_norm in _SENSITIVE_MAPPING_KEYS:
                sanitized_map[key] = "[REDACTED]"
                continue
            sanitized_map[key] = sanitize_desktop_payload(
                raw_val,
                max_depth=max_depth - 1,
                max_str_chars=max_str_chars,
                max_items=max_items,
            )
        return sanitized_map
    if isinstance(payload, (list, tuple, set, frozenset)):
        items = list(payload)[:max_items]
        return [
            sanitize_desktop_payload(
                item,
                max_depth=max_depth - 1,
                max_str_chars=max_str_chars,
                max_items=max_items,
            )
            for item in items
        ]
    return sanitize_desktop_text(str(payload), max_chars=max_str_chars)


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze_value(item) for item in value)
    return value


def _thaw_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _thaw_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw_value(item) for item in value]
    return value


def _freeze_sanitized_mapping(
    data: Mapping[str, Any] | None,
    *,
    max_depth: int = 6,
    max_str_chars: int = 512,
    max_items: int = 64,
) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        return MappingProxyType({})
    cleaned = sanitize_desktop_payload(
        data,
        max_depth=max_depth,
        max_str_chars=max_str_chars,
        max_items=max_items,
    )
    if not isinstance(cleaned, Mapping):
        return MappingProxyType({})
    return _freeze_value(cleaned)


def resolve_food_action_hint(food_name: str) -> str:
    """按食物名称确定性映射到桌宠投喂动作槽位（零 LLM 调用）。"""
    cleaned = sanitize_desktop_text(food_name, max_chars=64).lower()
    if not cleaned:
        return "eat_snack"
    for keywords, action_hint in _FOOD_KEYWORD_ACTION_RULES:
        if any(keyword in cleaned for keyword in keywords):
            return action_hint
    return "eat_snack"


@dataclass(frozen=True)
class DesktopMicroState:
    """桌面陪伴微状态只读投影（纯数据派生，绝不反向写回状态机或系统前缀）。"""

    pose_hint: str = "idle"
    mood_flavor: str = "neutral"
    energy_band: str = "normal"
    is_sleeping: bool = False
    is_awake_recently: bool = False
    pending_approval_count: int = 0
    background_glint: str = "none"

    def __post_init__(self) -> None:
        is_sleeping = _safe_bool(self.is_sleeping, default=False)
        is_awake_recently = _safe_bool(self.is_awake_recently, default=False)
        pose = sanitize_desktop_text(self.pose_hint, max_chars=64).lower()
        if not pose or not _SAFE_TOKEN_RE.fullmatch(pose):
            pose = "idle"
        flavor = sanitize_desktop_text(self.mood_flavor, max_chars=32).lower()
        if flavor not in DESKTOP_VALID_AFFECT_FLAVORS:
            flavor = "neutral"
        band = sanitize_desktop_text(self.energy_band, max_chars=16).lower()
        if band not in DESKTOP_VALID_ENERGY_BANDS:
            band = "sleeping" if is_sleeping else "normal"
        glint = sanitize_desktop_text(self.background_glint, max_chars=16).lower()
        if glint not in DESKTOP_VALID_BACKGROUND_GLINTS:
            glint = "none"
        pending = _safe_non_negative_int(self.pending_approval_count, default=0)

        object.__setattr__(self, "pose_hint", pose)
        object.__setattr__(self, "mood_flavor", flavor)
        object.__setattr__(self, "energy_band", band)
        object.__setattr__(self, "is_sleeping", is_sleeping)
        object.__setattr__(self, "is_awake_recently", is_awake_recently)
        object.__setattr__(self, "pending_approval_count", pending)
        object.__setattr__(self, "background_glint", glint)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pose_hint": self.pose_hint,
            "mood_flavor": self.mood_flavor,
            "energy_band": self.energy_band,
            "is_sleeping": self.is_sleeping,
            "is_awake_recently": self.is_awake_recently,
            "pending_approval_count": self.pending_approval_count,
            "background_glint": self.background_glint,
        }


def derive_desktop_micro_state(
    *,
    activity_mode: str = "活跃",
    energy: float = 80.0,
    satiety: float = 70.0,
    affect_flavor_id: str | None = None,
    affect_stage: str | None = None,
    is_awake_recently: bool = False,
    pending_approval_count: int = 0,
    background_activity: str = "none",
    expression_avatar_motion: str = "",
) -> DesktopMicroState:
    """纯函数：仅从核心只读状态、情绪味道与表达规划字段派生 `DesktopMicroState`。

    零副作用、零反向写回、零前缀缓存污染。
    """
    _ = _finite_float(satiety, default=70.0)
    mode = sanitize_desktop_text(activity_mode, max_chars=16) or "活跃"
    energy_val = _finite_float(energy, default=80.0)
    is_sleeping = mode == "休眠"
    awake_flag = _safe_bool(is_awake_recently, default=False) and not is_sleeping
    pending_count = _safe_non_negative_int(pending_approval_count, default=0)

    if is_sleeping:
        energy_band = "sleeping"
    elif energy_val >= 70.0 and mode == "活跃":
        energy_band = "high"
    elif energy_val < 35.0 or mode == "犯困":
        energy_band = "low"
    else:
        energy_band = "normal"

    raw_flavor = sanitize_desktop_text(affect_flavor_id or "", max_chars=32).lower()
    mood_flavor = raw_flavor if raw_flavor in DESKTOP_VALID_AFFECT_FLAVORS else "neutral"
    stage_clean = sanitize_desktop_text(affect_stage or "", max_chars=32).lower()

    raw_bg = sanitize_desktop_text(background_activity, max_chars=16).lower()
    background_glint = raw_bg if raw_bg in DESKTOP_VALID_BACKGROUND_GLINTS else "none"
    if is_sleeping:
        background_glint = "none"
    elif background_glint == "none" and pending_count > 0:
        background_glint = "approval"

    explicit_motion = sanitize_desktop_text(expression_avatar_motion, max_chars=64).lower()
    if is_sleeping:
        pose_hint = "act_nap"
    elif explicit_motion and _SAFE_TOKEN_RE.fullmatch(explicit_motion):
        pose_hint = explicit_motion
    elif background_glint in _BACKGROUND_GLINT_POSE_MAP:
        pose_hint = _BACKGROUND_GLINT_POSE_MAP[background_glint]
    elif mood_flavor != "neutral":
        if mood_flavor == "angry" and stage_clean == "cooling":
            pose_hint = "click_shy"
        else:
            pose_hint = _FLAVOR_POSE_MAP.get(mood_flavor, "idle")
    elif awake_flag:
        pose_hint = "act_stretch"
    elif mode == "犯困" or energy_band == "low":
        pose_hint = "act_yawn"
    elif mode == "摸鱼":
        pose_hint = "whisper_daydream"
    else:
        pose_hint = "idle"

    return DesktopMicroState(
        pose_hint=pose_hint,
        mood_flavor=mood_flavor,
        energy_band=energy_band,
        is_sleeping=is_sleeping,
        is_awake_recently=awake_flag,
        pending_approval_count=pending_count,
        background_glint=background_glint,
    )


@dataclass(frozen=True)
class DesktopAffectItemView:
    """单条活跃情绪味道的只读视图（仅面向本机主人控制面板只读观测，严禁注入 LLM Prompt）。"""

    flavor_id: str
    label_zh: str = ""
    polarity: str = "neutral"
    target_scope: str = "owner"
    stage: str = "active"
    remaining_seconds: int = 0
    intensity: float = 0.0

    def __post_init__(self) -> None:
        fid = sanitize_desktop_text(self.flavor_id, max_chars=32).lower()
        if fid not in DESKTOP_VALID_AFFECT_FLAVORS:
            raise ValueError(f"不支持的情绪味道标识: {self.flavor_id!r}")
        polarity = sanitize_desktop_text(self.polarity, max_chars=16).lower()
        if polarity not in DESKTOP_VALID_POLARITIES:
            polarity = "neutral"
        scope = sanitize_desktop_text(self.target_scope, max_chars=16).lower()
        if scope not in DESKTOP_VALID_TARGET_SCOPES:
            scope = "owner"
        stage = sanitize_desktop_text(self.stage, max_chars=32).lower() or "active"
        if not _SAFE_TOKEN_RE.fullmatch(stage):
            stage = "active"
        label = sanitize_desktop_text(self.label_zh, max_chars=48) or fid
        remaining = _non_negative_int(self.remaining_seconds, default=0)
        raw_intensity = _finite_float(self.intensity, default=0.0)
        clamped_intensity = round(max(0.0, min(1.0, raw_intensity)), 3)

        object.__setattr__(self, "flavor_id", fid)
        object.__setattr__(self, "label_zh", label)
        object.__setattr__(self, "polarity", polarity)
        object.__setattr__(self, "target_scope", scope)
        object.__setattr__(self, "stage", stage)
        object.__setattr__(self, "remaining_seconds", remaining)
        object.__setattr__(self, "intensity", clamped_intensity)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> DesktopAffectItemView:
        return cls(
            flavor_id=str(data.get("flavor_id", "")),
            label_zh=str(data.get("label_zh", "")),
            polarity=str(data.get("polarity", "neutral")),
            target_scope=str(data.get("target_scope", "owner")),
            stage=str(data.get("stage", "active")),
            remaining_seconds=_non_negative_int(data.get("remaining_seconds", 0), default=0),
            intensity=_finite_float(data.get("intensity", 0.0), default=0.0),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "flavor_id": self.flavor_id,
            "label_zh": self.label_zh,
            "polarity": self.polarity,
            "target_scope": self.target_scope,
            "stage": self.stage,
            "remaining_seconds": self.remaining_seconds,
            "intensity": self.intensity,
        }


@dataclass(frozen=True)
class DesktopAffectView:
    """8 维情绪味道层脱敏只读摘要视图。"""

    enabled: bool = True
    has_active: bool = False
    dominant_polarity: str = "neutral"
    is_moderate_negative: bool = False
    active_items: tuple[DesktopAffectItemView, ...] = ()
    last_turn_closed_cleanly: bool = False
    offline_gap_detected: bool = False

    def __post_init__(self) -> None:
        polarity = sanitize_desktop_text(self.dominant_polarity, max_chars=16).lower()
        if polarity not in DESKTOP_VALID_POLARITIES:
            polarity = "neutral"
        items: list[DesktopAffectItemView] = []
        for item in self.active_items:
            if isinstance(item, DesktopAffectItemView):
                items.append(item)
            elif isinstance(item, Mapping):
                items.append(DesktopAffectItemView.from_mapping(item))
        frozen_items = tuple(items[:4])

        object.__setattr__(self, "enabled", _safe_bool(self.enabled, default=True))
        object.__setattr__(
            self,
            "has_active",
            _safe_bool(self.has_active, default=False) or bool(frozen_items),
        )
        object.__setattr__(self, "dominant_polarity", polarity)
        object.__setattr__(
            self,
            "is_moderate_negative",
            _safe_bool(self.is_moderate_negative, default=False),
        )
        object.__setattr__(self, "active_items", frozen_items)
        object.__setattr__(
            self,
            "last_turn_closed_cleanly",
            _safe_bool(self.last_turn_closed_cleanly, default=False),
        )
        object.__setattr__(
            self,
            "offline_gap_detected",
            _safe_bool(self.offline_gap_detected, default=False),
        )

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> DesktopAffectView:
        if not isinstance(data, Mapping):
            return cls()
        raw_items = data.get("active_items", ())
        items: list[DesktopAffectItemView] = []
        if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes)):
            for raw in raw_items:
                if isinstance(raw, DesktopAffectItemView):
                    items.append(raw)
                elif isinstance(raw, Mapping):
                    try:
                        items.append(DesktopAffectItemView.from_mapping(raw))
                    except ValueError:
                        continue
        return cls(
            enabled=_safe_bool(data.get("enabled", True), default=True),
            has_active=_safe_bool(data.get("has_active", bool(items)), default=bool(items)),
            dominant_polarity=str(data.get("dominant_polarity", "neutral")),
            is_moderate_negative=_safe_bool(data.get("is_moderate_negative", False), default=False),
            active_items=tuple(items),
            last_turn_closed_cleanly=_safe_bool(
                data.get("last_turn_closed_cleanly", False), default=False
            ),
            offline_gap_detected=_safe_bool(data.get("offline_gap_detected", False), default=False),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "has_active": self.has_active,
            "dominant_polarity": self.dominant_polarity,
            "is_moderate_negative": self.is_moderate_negative,
            "active_items": [item.to_dict() for item in self.active_items],
            "last_turn_closed_cleanly": self.last_turn_closed_cleanly,
            "offline_gap_detected": self.offline_gap_detected,
        }


@dataclass(frozen=True)
class DesktopStateSnapshot:
    """`GET /api/v1/state` 返回的冻结脱敏只读生命体快照（`protocol_version = 1`）。"""

    protocol_version: int = DESKTOP_PROTOCOL_VERSION
    boot_id: str = ""
    event_seq: int = 0
    activity_mode: str = "活跃"
    levels: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))
    affect: DesktopAffectView = field(default_factory=DesktopAffectView)
    wake_state: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    dashboard: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    token_budget: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    provider_health: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    pending_approval_count: int = 0
    micro_state: DesktopMicroState = field(default_factory=DesktopMicroState)
    background_glint: str = "none"
    updated_at: int = 0

    def __post_init__(self) -> None:
        proto_ver = _strict_int(self.protocol_version, field_name="protocol_version")
        if proto_ver != DESKTOP_PROTOCOL_VERSION:
            raise ValueError(f"不支持的桌面桥接协议版本: {self.protocol_version!r}")
        boot_id = sanitize_desktop_text(self.boot_id, max_chars=64)
        event_seq = _non_negative_int(self.event_seq, default=0)
        mode = sanitize_desktop_text(self.activity_mode, max_chars=16) or "活跃"

        clean_levels: dict[str, float] = {}
        if isinstance(self.levels, Mapping):
            for k, v in self.levels.items():
                key = sanitize_desktop_text(str(k), max_chars=32)
                if key:
                    clean_levels[key] = round(_finite_float(v, default=0.0), 2)

        affect_view = (
            self.affect
            if isinstance(self.affect, DesktopAffectView)
            else DesktopAffectView.from_mapping(
                self.affect if isinstance(self.affect, Mapping) else None
            )
        )
        micro = (
            self.micro_state
            if isinstance(self.micro_state, DesktopMicroState)
            else DesktopMicroState()
        )
        glint = sanitize_desktop_text(self.background_glint, max_chars=16).lower()
        if glint not in DESKTOP_VALID_BACKGROUND_GLINTS:
            glint = micro.background_glint

        object.__setattr__(self, "protocol_version", DESKTOP_PROTOCOL_VERSION)
        object.__setattr__(self, "boot_id", boot_id)
        object.__setattr__(self, "event_seq", event_seq)
        object.__setattr__(self, "activity_mode", mode)
        object.__setattr__(self, "levels", MappingProxyType(clean_levels))
        object.__setattr__(self, "affect", affect_view)
        object.__setattr__(self, "wake_state", _freeze_sanitized_mapping(self.wake_state))
        object.__setattr__(self, "dashboard", _freeze_sanitized_mapping(self.dashboard))
        object.__setattr__(self, "token_budget", _freeze_sanitized_mapping(self.token_budget))
        object.__setattr__(
            self,
            "provider_health",
            _freeze_sanitized_mapping(self.provider_health),
        )
        object.__setattr__(
            self,
            "pending_approval_count",
            _non_negative_int(self.pending_approval_count, default=0),
        )
        object.__setattr__(self, "micro_state", micro)
        object.__setattr__(self, "background_glint", glint)
        object.__setattr__(self, "updated_at", _non_negative_int(self.updated_at, default=0))

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_version": self.protocol_version,
            "boot_id": self.boot_id,
            "event_seq": self.event_seq,
            "activity_mode": self.activity_mode,
            "levels": dict(self.levels),
            "affect": self.affect.to_dict(),
            "wake_state": _thaw_value(self.wake_state),
            "dashboard": _thaw_value(self.dashboard),
            "token_budget": _thaw_value(self.token_budget),
            "provider_health": _thaw_value(self.provider_health),
            "pending_approval_count": self.pending_approval_count,
            "micro_state": self.micro_state.to_dict(),
            "background_glint": self.background_glint,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class DesktopMemoryCandidateView:
    """`GET /api/v1/memory/pending` 返回的单条脱敏待审批候选记忆视图。"""

    candidate_id: int
    category: str
    summary: str
    source_kind: str = "inferred"
    confidence: float = 0.0
    conflict_status: str = "none"
    conflict_target_ids: tuple[int, ...] = ()
    evidence_count: int = 1
    created_at: int = 0
    expires_at: int | None = None

    def __post_init__(self) -> None:
        cid = _strict_int(self.candidate_id, field_name="candidate_id")
        if cid <= 0:
            raise ValueError(f"candidate_id 必须为正整数: {self.candidate_id!r}")
        category = sanitize_desktop_text(self.category, max_chars=48) or "general"
        summary = sanitize_desktop_text(self.summary, max_chars=240)
        src = sanitize_desktop_text(self.source_kind, max_chars=32).lower()
        if src not in DESKTOP_VALID_MEMORY_SOURCE_KINDS:
            src = "inferred"
        conf = max(0.0, min(1.0, _finite_float(self.confidence, default=0.0)))
        conflict = sanitize_desktop_text(self.conflict_status, max_chars=32).lower()
        if conflict not in DESKTOP_VALID_CONFLICT_STATUSES:
            conflict = "none"
        targets = _extract_positive_int_ids(self.conflict_target_ids, max_items=8)
        evidence = max(1, _non_negative_int(self.evidence_count, default=1))
        created = _non_negative_int(self.created_at, default=0)
        expires: int | None = None
        if self.expires_at is not None:
            expires = _non_negative_int(self.expires_at, default=0)

        object.__setattr__(self, "candidate_id", cid)
        object.__setattr__(self, "category", category)
        object.__setattr__(self, "summary", summary)
        object.__setattr__(self, "source_kind", src)
        object.__setattr__(self, "confidence", round(conf, 4))
        object.__setattr__(self, "conflict_status", conflict)
        object.__setattr__(self, "conflict_target_ids", targets)
        object.__setattr__(self, "evidence_count", evidence)
        object.__setattr__(self, "created_at", created)
        object.__setattr__(self, "expires_at", expires)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> DesktopMemoryCandidateView:
        raw_id = data.get("candidate_id", data.get("id"))
        cid = _strict_int(raw_id, field_name="candidate_id")
        targets = _extract_positive_int_ids(data.get("conflict_target_ids", ()), max_items=8)
        return cls(
            candidate_id=cid,
            category=str(data.get("category", "general")),
            summary=str(data.get("summary", data.get("content", ""))),
            source_kind=str(data.get("source_kind", "inferred")),
            confidence=_finite_float(data.get("confidence", 0.0), default=0.0),
            conflict_status=str(data.get("conflict_status", "none")),
            conflict_target_ids=targets,
            evidence_count=_safe_non_negative_int(data.get("evidence_count", 1), default=1),
            created_at=_safe_non_negative_int(data.get("created_at", 0), default=0),
            expires_at=(
                None
                if data.get("expires_at") is None
                else _safe_non_negative_int(data.get("expires_at"), default=0)
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "category": self.category,
            "summary": self.summary,
            "source_kind": self.source_kind,
            "confidence": self.confidence,
            "conflict_status": self.conflict_status,
            "conflict_target_ids": list(self.conflict_target_ids),
            "evidence_count": self.evidence_count,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class DesktopTouchEvent:
    """`POST /api/v1/events/touch` 入站物理抚摸事件（严格白名单枚举校验）。"""

    zone: str
    gesture: str
    client_ts: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.zone, str):
            raise ValueError("touch zone 必须为字符串（仅允许 head/cheek/body）")
        if not isinstance(self.gesture, str):
            raise ValueError("touch gesture 必须为字符串（仅允许 tap/double_tap/stroke）")
        norm_zone = self.zone.strip().lower()
        norm_gesture = self.gesture.strip().lower()
        if norm_zone not in DESKTOP_VALID_TOUCH_ZONES:
            raise ValueError(f"非法的 touch zone: {self.zone!r}（仅允许 head / cheek / body）")
        if norm_gesture not in DESKTOP_VALID_TOUCH_GESTURES:
            raise ValueError(
                f"非法的 touch gesture: {self.gesture!r}（仅允许 tap / double_tap / stroke）"
            )
        ts: int | None = None
        if self.client_ts is not None:
            parsed_ts = _strict_int(self.client_ts, field_name="client_ts")
            if parsed_ts < 0:
                raise ValueError(f"client_ts 不能为负数: {parsed_ts}")
            ts = parsed_ts

        object.__setattr__(self, "zone", norm_zone)
        object.__setattr__(self, "gesture", norm_gesture)
        object.__setattr__(self, "client_ts", ts)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> DesktopTouchEvent:
        if not isinstance(data, Mapping):
            raise ValueError("touch 事件载荷必须为对象")
        return cls(
            zone=data.get("zone", ""),
            gesture=data.get("gesture", ""),
            client_ts=data.get("client_ts"),
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "zone": self.zone,
            "gesture": self.gesture,
        }
        if self.client_ts is not None:
            payload["client_ts"] = self.client_ts
        return payload


@dataclass(frozen=True)
class DesktopFeedResult:
    """`POST /api/v1/actions/feed` 返回的脱敏结构化投喂结算结果。"""

    accepted: bool
    rejected_reason: str = ""
    food_name: str = ""
    satiety_before: float = 0.0
    satiety_after: float = 0.0
    mood_before: float = 0.0
    mood_after: float = 0.0
    applied_mood_delta: float = 0.0
    satiety_label: str = "刚好"
    action_hint: str = ""

    def __post_init__(self) -> None:
        food = sanitize_desktop_text(self.food_name, max_chars=64)
        reason = sanitize_desktop_text(self.rejected_reason, max_chars=128)
        label = sanitize_desktop_text(self.satiety_label, max_chars=24) or "刚好"
        raw_hint = sanitize_desktop_text(self.action_hint, max_chars=48).lower()
        hint = (
            raw_hint
            if raw_hint and _SAFE_TOKEN_RE.fullmatch(raw_hint)
            else resolve_food_action_hint(food)
        )

        object.__setattr__(self, "accepted", _safe_bool(self.accepted, default=False))
        object.__setattr__(self, "rejected_reason", reason)
        object.__setattr__(self, "food_name", food)
        object.__setattr__(self, "satiety_before", round(_finite_float(self.satiety_before), 2))
        object.__setattr__(self, "satiety_after", round(_finite_float(self.satiety_after), 2))
        object.__setattr__(self, "mood_before", round(_finite_float(self.mood_before), 2))
        object.__setattr__(self, "mood_after", round(_finite_float(self.mood_after), 2))
        object.__setattr__(
            self,
            "applied_mood_delta",
            round(_finite_float(self.applied_mood_delta), 2),
        )
        object.__setattr__(self, "satiety_label", label)
        object.__setattr__(self, "action_hint", hint)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> DesktopFeedResult:
        return cls(
            accepted=_safe_bool(data.get("accepted", False), default=False),
            rejected_reason=str(data.get("rejected_reason", "")),
            food_name=str(data.get("food_name", "")),
            satiety_before=_finite_float(data.get("satiety_before", 0.0)),
            satiety_after=_finite_float(data.get("satiety_after", 0.0)),
            mood_before=_finite_float(data.get("mood_before", 0.0)),
            mood_after=_finite_float(data.get("mood_after", 0.0)),
            applied_mood_delta=_finite_float(data.get("applied_mood_delta", 0.0)),
            satiety_label=str(data.get("satiety_label", "刚好")),
            action_hint=str(data.get("action_hint", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "rejected_reason": self.rejected_reason,
            "food_name": self.food_name,
            "satiety_before": self.satiety_before,
            "satiety_after": self.satiety_after,
            "mood_before": self.mood_before,
            "mood_after": self.mood_after,
            "applied_mood_delta": self.applied_mood_delta,
            "satiety_label": self.satiety_label,
            "action_hint": self.action_hint,
        }


@dataclass(frozen=True)
class DesktopDoctorCheckView:
    """`GET /api/v1/doctor/summary` 单项只读诊断检查脱敏视图。"""

    name: str
    status: str
    error_category: str = ""
    advice: str = ""

    def __post_init__(self) -> None:
        name = sanitize_desktop_text(self.name, max_chars=64).lower()
        if not name or not _SAFE_TOKEN_RE.fullmatch(name):
            raise ValueError(f"非法的 doctor 检查名称: {self.name!r}")
        status = sanitize_desktop_text(self.status, max_chars=16).upper()
        if status not in DESKTOP_VALID_DOCTOR_STATUSES:
            raise ValueError(f"非法的 doctor 检查状态: {self.status!r}")
        category = sanitize_desktop_text(self.error_category, max_chars=64).lower()
        advice = sanitize_desktop_text(self.advice, max_chars=180)

        object.__setattr__(self, "name", name)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "error_category", category)
        object.__setattr__(self, "advice", advice)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> DesktopDoctorCheckView:
        return cls(
            name=str(data.get("name", "")),
            status=str(data.get("status", "")),
            error_category=str(data.get("error_category", "")),
            advice=str(data.get("advice", "")),
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "status": self.status,
            "error_category": self.error_category,
            "advice": self.advice,
        }


@dataclass(frozen=True)
class DesktopDoctorSummary:
    """`GET /api/v1/doctor/summary` 返回的脱敏只读诊断摘要（零写盘）。"""

    schema_version: int = 1
    mode: str = "offline"
    summary: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({"pass": 0, "warn": 0, "fail": 0, "skipped": 0})
    )
    checks: tuple[DesktopDoctorCheckView, ...] = ()
    checked_at: int = 0

    def __post_init__(self) -> None:
        schema_ver = _strict_int(self.schema_version, field_name="schema_version")
        if schema_ver != 1:
            raise ValueError(f"不支持的 doctor schema_version: {self.schema_version!r}")
        checked = _strict_int(self.checked_at, field_name="checked_at")
        if checked < 0:
            raise ValueError(f"checked_at 不能为负数: {checked}")
        mode = sanitize_desktop_text(self.mode, max_chars=16).lower()
        if mode not in {"offline", "live"}:
            mode = "offline"
        parsed_checks: list[DesktopDoctorCheckView] = []
        for item in self.checks:
            if isinstance(item, DesktopDoctorCheckView):
                parsed_checks.append(item)
            elif isinstance(item, Mapping):
                parsed_checks.append(DesktopDoctorCheckView.from_mapping(item))
        frozen_checks = tuple(parsed_checks)

        counts = {"pass": 0, "warn": 0, "fail": 0, "skipped": 0}
        if frozen_checks:
            for check in frozen_checks:
                counts[check.status.lower()] += 1
        elif isinstance(self.summary, Mapping):
            for key in ("pass", "warn", "fail", "skipped"):
                counts[key] = _safe_non_negative_int(self.summary.get(key, 0), default=0)

        object.__setattr__(self, "schema_version", 1)
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "summary", MappingProxyType(counts))
        object.__setattr__(self, "checks", frozen_checks)
        object.__setattr__(self, "checked_at", checked)

    @property
    def exit_code(self) -> int:
        return 1 if self.summary.get("fail", 0) > 0 else 0

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any] | None,
        *,
        checked_at: int | None = None,
    ) -> DesktopDoctorSummary:
        if checked_at is not None:
            resolved_checked_at = _strict_int(checked_at, field_name="checked_at")
            if resolved_checked_at < 0:
                raise ValueError(f"checked_at 不能为负数: {resolved_checked_at}")
        else:
            raw_checked = data.get("checked_at", 0) if isinstance(data, Mapping) else 0
            resolved_checked_at = _safe_non_negative_int(raw_checked, default=0)

        if not isinstance(data, Mapping):
            return cls(checked_at=resolved_checked_at)
        schema_ver = _strict_int(data.get("schema_version", 1), field_name="schema_version")
        raw_checks = data.get("checks", ())
        checks: list[DesktopDoctorCheckView] = []
        if isinstance(raw_checks, Sequence) and not isinstance(raw_checks, (str, bytes)):
            for item in raw_checks:
                if isinstance(item, DesktopDoctorCheckView):
                    checks.append(item)
                elif isinstance(item, Mapping):
                    try:
                        checks.append(DesktopDoctorCheckView.from_mapping(item))
                    except ValueError:
                        continue
        raw_summary = data.get("summary")
        summary_map = raw_summary if isinstance(raw_summary, Mapping) else {}
        return cls(
            schema_version=schema_ver,
            mode=str(data.get("mode", "offline")),
            summary=summary_map,
            checks=tuple(checks),
            checked_at=resolved_checked_at,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "mode": self.mode,
            "summary": dict(self.summary),
            "checks": [check.to_dict() for check in self.checks],
            "checked_at": self.checked_at,
            "exit_code": self.exit_code,
        }
