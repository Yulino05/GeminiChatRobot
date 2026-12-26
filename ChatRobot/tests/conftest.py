"""pytest 路径引导配置，确保直接运行 pytest 时可导入 src/ 下的模块。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("MUAI_DISABLE_FILE_LOGS", "1")

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
