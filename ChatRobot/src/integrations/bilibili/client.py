"""B 站只读协议客户端（Layer 1：视频元数据、字幕、热评、搜索；严禁依赖 core/brain）。"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from integrations.bilibili.auth import DEFAULT_BILI_HEADERS, BiliAuthManager, wbi_sign
from integrations.bilibili.url_parser import extract_bvid, normalize_bili_video_url

logger = logging.getLogger(__name__)

_VIEW_API_URL = "https://api.bilibili.com/x/web-interface/view"
_PLAYER_WBI_URL = "https://api.bilibili.com/x/player/wbi/v2"
_REPLY_MAIN_URL = "https://api.bilibili.com/x/v2/reply/main"
_REPLY_ADD_URL = "https://api.bilibili.com/x/v2/reply/add"
_MSGFEED_AT_URL = "https://api.bilibili.com/x/msgfeed/at"
_SEARCH_WBI_URL = "https://api.bilibili.com/x/web-interface/wbi/search/type"

# B 站高危风控 / 验证码 / 拦截错误码（命中立即触发 Layer 2 熔断器切只读）
BILI_RISK_ERROR_CODES: tuple[int, ...] = (412, -352, 12002, 12015, 12025, 12051)

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(text: str) -> str:
    return html.unescape(_HTML_TAG_RE.sub("", text or "")).strip()


def _parse_duration_str(raw: Any) -> int:
    """将 B 站搜索结果里的时长（秒数或 `MM:SS` / `HH:MM:SS`）转为整数秒。"""
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    text = str(raw or "").strip()
    if not text:
        return 0
    if text.isdigit():
        return int(text)
    parts = text.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 2:
        return max(0, nums[0] * 60 + nums[1])
    if len(nums) == 3:
        return max(0, nums[0] * 3600 + nums[1] * 60 + nums[2])
    return 0


@dataclass(frozen=True)
class BiliVideoInfo:
    bvid: str
    aid: int
    cid: int
    title: str
    author: str
    description: str
    duration_sec: int
    view_count: int = 0
    like_count: int = 0
    pic_url: str = ""
    tname: str = ""

    @property
    def source_url(self) -> str:
        return normalize_bili_video_url(self.bvid)


@dataclass(frozen=True)
class BiliCommentItem:
    rpid: int
    author: str
    content: str
    likes: int = 0


@dataclass(frozen=True)
class BiliSearchItem:
    bvid: str
    title: str
    author: str
    duration_sec: int
    source_url: str
    description: str = ""
    play_count: int = 0


@dataclass(frozen=True)
class BiliAtNotification:
    """B 站「@我的」评论通知项（仅保留视频评论区条目）。"""

    notify_id: int
    rpid: int
    root_rpid: int
    parent_rpid: int
    oid: int
    bvid: str
    video_title: str
    sender_mid: str
    sender_name: str
    content: str
    created_at: int
    root_content: str = ""
    parent_content: str = ""


@dataclass(frozen=True)
class BiliPostCommentResult:
    """B 站发评 API 返回结构（供 Layer 2 熔断器精确识别 HTTP 412 与风控错误码）。"""

    ok: bool
    code: int
    http_status: int
    rpid: int | None = None
    message: str = ""
    success_toast: str = ""
    success_action: int = 0


class BilibiliClient:
    """纯只读 B 站 Web API 客户端（Phase 1 零写操作风险）。"""

    def __init__(
        self,
        *,
        auth: BiliAuthManager | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 12.0,
    ) -> None:
        self.auth = auth
        self._external_client = http_client
        self._owned_client: httpx.AsyncClient | None = None
        self.timeout = max(2.0, float(timeout))

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None:
            self._owned_client = httpx.AsyncClient(
                headers=dict(DEFAULT_BILI_HEADERS),
                timeout=self.timeout,
            )
        return self._owned_client

    async def aclose(self) -> None:
        if self._owned_client is not None:
            await self._owned_client.aclose()
            self._owned_client = None

    def _headers(self) -> dict[str, str]:
        if self.auth is not None:
            return self.auth.build_auth_headers()
        return dict(DEFAULT_BILI_HEADERS)

    async def _sign_params(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.auth is None:
            return dict(params)
        img_key, sub_key = await self.auth.get_wbi_keys(self._get_client())
        return wbi_sign(params, img_key, sub_key)

    async def get_video_info(self, bvid: str) -> BiliVideoInfo:
        """查询视频基础元数据（标题、UP主、简介、时长、cid/aid、封面图）。"""
        clean_bvid = (bvid or "").strip()
        if not clean_bvid:
            raise ValueError("bvid 不能为空")
        client = self._get_client()
        resp = await client.get(
            _VIEW_API_URL,
            params={"bvid": clean_bvid},
            headers=self._headers(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        if int(payload.get("code", -1)) != 0:
            raise RuntimeError(f"获取视频信息失败 ({clean_bvid}): {payload.get('message') or payload}")
        data = payload.get("data") or {}
        owner = data.get("owner") or {}
        stat = data.get("stat") or {}
        pages = data.get("pages") or []
        cid = int(data.get("cid") or (pages[0].get("cid") if pages else 0) or 0)
        return BiliVideoInfo(
            bvid=str(data.get("bvid") or clean_bvid),
            aid=int(data.get("aid") or 0),
            cid=cid,
            title=str(data.get("title") or "").strip(),
            author=str(owner.get("name") or "").strip(),
            description=str(data.get("desc") or "").strip(),
            duration_sec=max(0, int(data.get("duration") or 0)),
            view_count=max(0, int(stat.get("view") or 0)),
            like_count=max(0, int(stat.get("like") or 0)),
            pic_url=str(data.get("pic") or "").strip(),
            tname=str(data.get("tname") or "").strip(),
        )

    async def get_video_subtitles(
        self,
        bvid: str,
        cid: int,
        *,
        aid: int | None = None,
        max_chars: int = 4000,
    ) -> list[str]:
        """拉取视频 CC/AI 字幕列表并提取首条可用字幕正文（失败静默返回空列表）。"""
        if not bvid or cid <= 0:
            return []
        client = self._get_client()
        params: dict[str, Any] = {"bvid": bvid, "cid": int(cid)}
        if aid:
            params["aid"] = int(aid)
        try:
            signed = await self._sign_params(params)
            resp = await client.get(
                _PLAYER_WBI_URL,
                params=signed,
                headers=self._headers(),
                timeout=self.timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
            if int(payload.get("code", -1)) != 0:
                return []
            sub_list = (((payload.get("data") or {}).get("subtitle") or {}).get("subtitles")) or []
            if not sub_list:
                return []

            # 优先中文/AI中文字幕
            chosen_url = ""
            for item in sub_list:
                lan = str(item.get("lan") or "").lower()
                url = str(item.get("subtitle_url") or "").strip()
                if url and ("zh" in lan or "cn" in lan):
                    chosen_url = url
                    break
            if not chosen_url:
                chosen_url = str(sub_list[0].get("subtitle_url") or "").strip()
            if not chosen_url:
                return []
            if chosen_url.startswith("//"):
                chosen_url = f"https:{chosen_url}"

            sub_resp = await client.get(chosen_url, headers=DEFAULT_BILI_HEADERS, timeout=self.timeout)
            sub_resp.raise_for_status()
            sub_json = sub_resp.json()
            body = sub_json.get("body") or []

            lines: list[str] = []
            total_chars = 0
            for seg in body:
                content = str(seg.get("content") or "").strip()
                if not content:
                    continue
                if total_chars + len(content) > max_chars:
                    break
                lines.append(content)
                total_chars += len(content)
            return lines
        except Exception as exc:
            logger.debug("拉取视频字幕失败 (%s): %s", bvid, exc)
            return []

    async def get_hot_comments(
        self,
        aid: int,
        *,
        limit: int = 10,
    ) -> list[BiliCommentItem]:
        """拉取视频热评抽样（mode=3 按热度排序，失败静默返回空列表）。"""
        if aid <= 0 or limit <= 0:
            return []
        client = self._get_client()
        try:
            resp = await client.get(
                _REPLY_MAIN_URL,
                params={"type": 1, "oid": int(aid), "mode": 3, "ps": min(20, int(limit))},
                headers=self._headers(),
                timeout=self.timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
            if int(payload.get("code", -1)) != 0:
                return []
            replies = ((payload.get("data") or {}).get("replies")) or []
            items: list[BiliCommentItem] = []
            for rep in replies[:limit]:
                msg = str(((rep.get("content") or {}).get("message")) or "").strip()
                if not msg:
                    continue
                member = rep.get("member") or {}
                items.append(
                    BiliCommentItem(
                        rpid=int(rep.get("rpid") or 0),
                        author=str(member.get("uname") or "").strip(),
                        content=msg[:240],
                        likes=max(0, int(rep.get("like") or 0)),
                    )
                )
            return items
        except Exception as exc:
            logger.debug("拉取视频热评失败 (aid=%s): %s", aid, exc)
            return []

    async def search_videos(
        self,
        keyword: str,
        *,
        limit: int = 5,
    ) -> list[BiliSearchItem]:
        """按关键词只读搜索 B 站视频（WBI 签名）。"""
        kw = (keyword or "").strip()
        if not kw or limit <= 0:
            return []
        client = self._get_client()
        params = {
            "search_type": "video",
            "keyword": kw,
            "page": 1,
            "page_size": min(20, int(limit)),
        }
        signed = await self._sign_params(params)
        resp = await client.get(
            _SEARCH_WBI_URL,
            params=signed,
            headers=self._headers(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        if int(payload.get("code", -1)) != 0:
            raise RuntimeError(f"B 站搜索失败 ({kw}): {payload.get('message') or payload}")
        raw_items = ((payload.get("data") or {}).get("result")) or []
        results: list[BiliSearchItem] = []
        for item in raw_items[:limit]:
            bvid = str(item.get("bvid") or "").strip()
            if not bvid:
                continue
            results.append(
                BiliSearchItem(
                    bvid=bvid,
                    title=_strip_html(str(item.get("title") or "")),
                    author=str(item.get("author") or "").strip(),
                    duration_sec=_parse_duration_str(item.get("duration")),
                    source_url=normalize_bili_video_url(bvid),
                    description=_strip_html(str(item.get("description") or ""))[:200],
                    play_count=max(0, int(item.get("play") or 0)),
                )
            )
        return results

    async def get_at_notifications(self, *, limit: int = 20) -> list[BiliAtNotification]:
        """拉取「@我的」通知列表，仅筛选视频评论区（type=reply / business_id=1）条目。"""
        client = self._get_client()
        resp = await client.get(
            _MSGFEED_AT_URL,
            params={"build": 0, "mobi_app": "web"},
            headers=self._headers(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        code = int(payload.get("code", -1))
        if code != 0:
            raise RuntimeError(f"拉取 B 站 @ 通知失败 (code={code}): {payload.get('message') or payload}")

        raw_items = ((payload.get("data") or {}).get("items")) or []
        notifications: list[BiliAtNotification] = []
        for entry in raw_items:
            item = entry.get("item") or {}
            item_type = str(item.get("type") or "").strip().lower()
            business_id = int(item.get("business_id") or 0)
            # 仅处理视频评论区 @ 提及（type == 'reply' 且 business_id == 1）
            if item_type != "reply" or business_id not in (0, 1):
                continue
            oid = int(item.get("subject_id") or 0)
            rpid = int(item.get("source_id") or 0)
            if oid <= 0 or rpid <= 0:
                continue
            root_id = int(item.get("root_id") or 0) or rpid
            parent_id = int(item.get("target_id") or 0) or rpid
            user = entry.get("user") or {}
            sender_mid = str(user.get("mid") or "").strip()
            sender_name = str(user.get("nickname") or "").strip() or f"B站用户({sender_mid})"
            content = str(item.get("source_content") or "").strip()
            root_content = str(item.get("root_reply_content") or "").strip()
            parent_content = str(item.get("target_reply_content") or "").strip()
            uri = str(item.get("uri") or "").strip()
            bvid = extract_bvid(uri) or ""
            notifications.append(
                BiliAtNotification(
                    notify_id=int(entry.get("id") or 0),
                    rpid=rpid,
                    root_rpid=root_id,
                    parent_rpid=parent_id,
                    oid=oid,
                    bvid=bvid,
                    video_title=str(item.get("title") or "").strip(),
                    sender_mid=sender_mid,
                    sender_name=sender_name,
                    content=content,
                    created_at=int(entry.get("at_time") or 0),
                    root_content=root_content,
                    parent_content=parent_content,
                )
            )
            if len(notifications) >= limit:
                break
        return notifications

    async def post_comment(
        self,
        *,
        oid: int,
        message: str,
        root: int = 0,
        parent: int = 0,
        comment_type: int = 1,
    ) -> BiliPostCommentResult:
        """向 B 站视频评论区发送评论/回复（仅由 Layer 2 在非 DRY_RUN 且通过全部限流后调用）。"""
        creds = self.auth.load_credentials() if self.auth is not None else None
        if creds is None or not creds.is_valid():
            return BiliPostCommentResult(
                ok=False,
                code=-101,
                http_status=401,
                message="缺少有效 B 站登录凭证",
            )

        client = self._get_client()
        data: dict[str, Any] = {
            "type": int(comment_type),
            "oid": int(oid),
            "message": message,
            "plat": 1,
            "csrf": creds.bili_jct,
        }
        if root > 0:
            data["root"] = int(root)
        if parent > 0:
            data["parent"] = int(parent)

        try:
            resp = await client.post(
                _REPLY_ADD_URL,
                data=data,
                headers=self._headers(),
                timeout=self.timeout,
            )
            http_status = int(resp.status_code)
            if http_status == 412:
                return BiliPostCommentResult(
                    ok=False,
                    code=412,
                    http_status=412,
                    message="HTTP 412 风控拦截",
                )
            if http_status >= 400:
                return BiliPostCommentResult(
                    ok=False,
                    code=http_status,
                    http_status=http_status,
                    message=f"HTTP {http_status}",
                )

            payload = resp.json()
            code = int(payload.get("code", -1))
            msg = str(payload.get("message") or "")
        except Exception as exc:
            logger.warning(
                "B 站发评请求异常 oid=%s (%s)",
                oid,
                type(exc).__name__,
            )
            return BiliPostCommentResult(
                ok=False,
                code=599,
                http_status=599,
                message=f"transport_or_decode_error:{type(exc).__name__}",
            )
        if code != 0:
            return BiliPostCommentResult(
                ok=False,
                code=code,
                http_status=http_status,
                message=msg,
            )
        resp_data = payload.get("data") or {}
        rpid_val = resp_data.get("rpid")
        return BiliPostCommentResult(
            ok=True,
            code=0,
            http_status=http_status,
            rpid=int(rpid_val) if rpid_val is not None else None,
            message=msg,
            success_toast=str(resp_data.get("success_toast") or "").strip(),
            success_action=int(resp_data.get("success_action") or 0),
        )
