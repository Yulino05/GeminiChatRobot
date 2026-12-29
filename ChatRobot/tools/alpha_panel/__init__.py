"""MUAI Local Alpha 控制面板独立前端子包（纯标准库，按目录隔离便于多 Agent 并行开发）。

对外入口：
- `AlphaPanelServer`、`build_mcp_server_config`、`main`
- `PANEL_CSRF_HEADER`、`PANEL_CSRF_VALUE`、`PANEL_SECTIONS`、`SENSITIVE_MASK_PLACEHOLDER`、`render_alpha_panel_html`
"""

from __future__ import annotations

from tools.alpha_panel.server import (
    DEFAULT_HOST,
    MAX_BODY_BYTES,
    MEMORY_APPROVALS_MESSAGE,
    PANEL_ASSETS_DIR,
    AlphaPanelServer,
    build_arg_parser,
    build_mcp_server_config,
    main,
)
from tools.alpha_panel.ui import (
    PANEL_CSRF_HEADER,
    PANEL_CSRF_VALUE,
    PANEL_SECTIONS,
    SENSITIVE_MASK_PLACEHOLDER,
    render_alpha_panel_html,
)

__all__ = [
    "AlphaPanelServer",
    "DEFAULT_HOST",
    "MAX_BODY_BYTES",
    "MEMORY_APPROVALS_MESSAGE",
    "PANEL_ASSETS_DIR",
    "PANEL_CSRF_HEADER",
    "PANEL_CSRF_VALUE",
    "PANEL_SECTIONS",
    "SENSITIVE_MASK_PLACEHOLDER",
    "build_arg_parser",
    "build_mcp_server_config",
    "main",
    "render_alpha_panel_html",
]
