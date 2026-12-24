"""MUAI Phase 6（预留占位）：B 站只读搜索动作接口契约。

边界红线：本轮仅锁定接口签名与数据结构，严禁包含网络抓取、登录态 Cookie 或 WBI 签名逻辑。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BiliSearchResult:
    """只读搜索结果轻量契约（不含私域或交互字段）。"""

    bvid: str
    title: str
    author: str
    duration_sec: int
    source_url: str
    description: str = ""

    @property
    def media_id(self) -> str:
        return f"bili:video:{self.bvid}"


class BiliSearchAction:
    """主大脑按需检索只读视频候选的接口占位。"""

    name: str = "bili_search"

    async def search_readonly(self, query: str, *, limit: int = 5) -> list[BiliSearchResult]:
        """预留接口：后续按需接入只读检索实现，当前版本不发起任何网络请求。"""
        raise NotImplementedError("Phase 6 预留占位：当前版本不含 B 站联网搜索或抓取实现")
