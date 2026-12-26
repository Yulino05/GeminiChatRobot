"""极其猫模块化测试套件（同时兼容标准库 unittest 与 pytest）。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# 离线单测期间禁止向正式 ChatRobot/logs/ 写入生产日志文件
os.environ.setdefault("MUAI_DISABLE_FILE_LOGS", "1")

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
SRC_DIR = PROJECT_ROOT / "src"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
