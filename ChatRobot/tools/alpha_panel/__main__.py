"""允许通过 `python -m tools.alpha_panel` 启动 MUAI Local Alpha 控制面板。"""

from __future__ import annotations

from tools.alpha_panel.server import main

if __name__ == "__main__":
    raise SystemExit(main())
