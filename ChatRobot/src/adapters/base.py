"""外设适配器基类与扩展指引。

如何接入新平台（例如 B站 `bilibili-api-python`、微信、Discord、Telegram）：
1. 在 `src/adapters/` 下新建一个文件（如 `bilibili.py`）；
2. 继承 `PlatformAdapter`，实现 `send_text`、`send_image`、`run_forever`；
3. 收到平台消息时，将其封装为 `IncomingMessage`，调用 `await self.brain.handle_incoming(msg, self)`；
4. 在 `src/main.py` 里把新外设加入运行列表即可——`src/core/` 大脑代码一行都不用改。
"""

from core.protocol import AdapterCapabilities, IncomingMessage, PlatformAdapter

__all__ = [
    "AdapterCapabilities",
    "IncomingMessage",
    "PlatformAdapter",
]
