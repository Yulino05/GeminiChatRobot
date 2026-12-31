"""Structured Outputs Schema 归一化与本地轻量校验。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

_TYPE_MAP = {
    "OBJECT": "object",
    "ARRAY": "array",
    "STRING": "string",
    "INTEGER": "integer",
    "NUMBER": "number",
    "BOOLEAN": "boolean",
    "NULL": "null",
}
_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.IGNORECASE | re.DOTALL)


def normalize_json_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """把 Gemini 风格大写类型和 nullable 字段转为标准 JSON Schema。"""

    def convert(value: Any) -> Any:
        if isinstance(value, list):
            return [convert(item) for item in value]
        if not isinstance(value, Mapping):
            return value
        result: dict[str, Any] = {}
        for key, item in value.items():
            if key == "nullable":
                continue
            if key == "type" and isinstance(item, str):
                item = _TYPE_MAP.get(item.upper(), item.lower())
            result[str(key)] = convert(item)
        if bool(value.get("nullable")) and "type" in result:
            current = result["type"]
            result["type"] = [current, "null"] if isinstance(current, str) else current
        return result

    return convert(schema)


def strip_json_fence(text: str) -> str:
    match = _JSON_FENCE_RE.match(text or "")
    return match.group(1).strip() if match else (text or "").strip()


def parse_and_validate_json(text: str, schema: Mapping[str, Any]) -> Any:
    """剥除 Markdown 围栏并验证必填字段、枚举与基础类型（fail-closed，不退回自由文本）。"""

    try:
        value = json.loads(strip_json_fence(text))
    except json.JSONDecodeError as exc:
        raise ValueError("structured_json_invalid") from exc
    _validate_value(value, normalize_json_schema(schema), path="$")
    return value


def _validate_value(value: Any, schema: Mapping[str, Any], *, path: str) -> None:
    expected = schema.get("type")
    allowed = expected if isinstance(expected, list) else [expected]
    if expected and not any(_matches_type(value, item) for item in allowed):
        raise ValueError(f"structured_schema_type:{path}")
    enum_values = schema.get("enum")
    if isinstance(enum_values, list) and enum_values and value not in enum_values:
        raise ValueError(f"structured_schema_enum:{path}")
    if isinstance(value, Mapping):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        for key in required:
            if key not in value:
                raise ValueError(f"structured_schema_required:{path}.{key}")
        if isinstance(properties, Mapping):
            for key, child_schema in properties.items():
                if key in value and isinstance(child_schema, Mapping):
                    _validate_value(value[key], child_schema, path=f"{path}.{key}")
    elif isinstance(value, list) and isinstance(schema.get("items"), Mapping):
        for index, item in enumerate(value):
            _validate_value(item, schema["items"], path=f"{path}[{index}]")


def _matches_type(value: Any, expected: Any) -> bool:
    if expected == "null":
        return value is None
    if expected == "object":
        return isinstance(value, Mapping)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    return True
