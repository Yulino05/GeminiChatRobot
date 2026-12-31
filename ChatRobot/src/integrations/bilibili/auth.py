"""B 站鉴权协议层：Web 二维码扫码登录（方式 A）、refresh_token 续期检测与 WBI 签名（12h 缓存）。"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from integrations.common.credentials import JsonCredentialStore
from integrations.common.readonly import extract_retry_after_seconds

logger = logging.getLogger("muai.bili.auth")

# B 站 WBI 签名官方重排映射表（64 位）
MIXIN_KEY_ENC_TAB: tuple[int, ...] = (
    46,
    47,
    18,
    2,
    53,
    8,
    23,
    32,
    15,
    50,
    10,
    31,
    58,
    3,
    45,
    35,
    27,
    43,
    5,
    49,
    33,
    9,
    42,
    19,
    29,
    28,
    14,
    39,
    12,
    38,
    41,
    13,
    37,
    48,
    7,
    16,
    24,
    55,
    40,
    61,
    26,
    17,
    0,
    1,
    60,
    51,
    30,
    4,
    22,
    25,
    54,
    21,
    56,
    59,
    6,
    63,
    57,
    62,
    11,
    36,
    20,
    34,
    44,
    52,
)
WBI_KEY_TTL_SECONDS: float = 12 * 3600.0
_WBI_FILTER_CHARS: str = "!'()*"

_QRCODE_GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
_QRCODE_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
_COOKIE_INFO_URL = "https://passport.bilibili.com/x/passport-login/web/cookie/info"
_REFRESH_COOKIE_URL = "https://passport.bilibili.com/x/passport-login/web/refresh"
_NAV_URL = "https://api.bilibili.com/x/web-interface/nav"

DEFAULT_BILI_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
}


def get_mixin_key(orig: str) -> str:
    """按 B 站 WBI 规则打乱 img_key + sub_key 并截取前 32 字符。"""
    return "".join(orig[i] for i in MIXIN_KEY_ENC_TAB if i < len(orig))[:32]


def extract_wbi_key_from_url(url: str) -> str:
    """从 nav 接口返回的 img_url / sub_url 中提取文件名 stem 作为 key。"""
    path = urlparse(url or "").path
    filename = path.rsplit("/", 1)[-1] if "/" in path else path
    return filename.split(".", 1)[0].strip()


def wbi_sign(
    params: dict[str, Any],
    img_key: str,
    sub_key: str,
    *,
    wts: int | None = None,
) -> dict[str, str]:
    """为 B 站 WBI 接口参数计算 `wts` 与 `w_rid` 签名。"""
    mixin_key = get_mixin_key(f"{img_key}{sub_key}")
    curr_time = int(wts if wts is not None else time.time())

    cleaned: dict[str, str] = {}
    for k, v in params.items():
        val = "".join(ch for ch in str(v) if ch not in _WBI_FILTER_CHARS)
        cleaned[str(k)] = val
    cleaned["wts"] = str(curr_time)

    ordered = dict(sorted(cleaned.items()))
    query = urlencode(ordered)
    w_rid = hashlib.md5(f"{query}{mixin_key}".encode()).hexdigest()
    ordered["w_rid"] = w_rid
    return ordered


@dataclass(frozen=True)
class BiliCredentials:
    """B 站独立小号登录凭证（仅存于 runtime/bili_credentials.json，严禁提交 Git）。"""

    sessdata: str
    bili_jct: str
    dede_user_id: str
    refresh_token: str = ""
    buvid3: str = ""
    updated_at: int = 0
    expires_at: int = 0

    def is_valid(self) -> bool:
        return bool(self.sessdata.strip() and self.bili_jct.strip() and self.dede_user_id.strip())

    def to_cookie_header(self) -> str:
        parts = [
            f"SESSDATA={self.sessdata}",
            f"bili_jct={self.bili_jct}",
            f"DedeUserID={self.dede_user_id}",
        ]
        if self.buvid3:
            parts.append(f"buvid3={self.buvid3}")
        return "; ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "SESSDATA": self.sessdata,
            "bili_jct": self.bili_jct,
            "DedeUserID": self.dede_user_id,
            "refresh_token": self.refresh_token,
            "buvid3": self.buvid3,
            "updated_at": self.updated_at or int(time.time()),
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BiliCredentials:
        return cls(
            sessdata=str(data.get("SESSDATA") or data.get("sessdata") or "").strip(),
            bili_jct=str(data.get("bili_jct") or "").strip(),
            dede_user_id=str(data.get("DedeUserID") or data.get("dede_user_id") or "").strip(),
            refresh_token=str(data.get("refresh_token") or "").strip(),
            buvid3=str(data.get("buvid3") or "").strip(),
            updated_at=int(data.get("updated_at") or 0),
            expires_at=int(data.get("expires_at") or 0),
        )


@dataclass(frozen=True)
class CredentialRefreshResult:
    """脱敏的凭证续期结果，禁止携带 Cookie、refresh token 或原始 URL。"""

    ok: bool
    reason_category: str
    refreshed_at: int = 0
    retry_after_seconds: int | None = None
    http_status: int | None = None

    @property
    def reason(self) -> str:
        return self.reason_category

    @property
    def refreshed(self) -> bool:
        return self.refreshed_at > 0

    @property
    def credentials_present(self) -> bool:
        return self.reason_category not in {"missing_credentials", "missing_refresh_token"}

    @property
    def rate_limited(self) -> bool:
        return self.reason_category == "credential_rate_limited"


class BiliAuthManager:
    """管理 B 站扫码凭证读写、Cookie 续期检测与 12 小时 WBI 密钥缓存。"""

    def __init__(self, credentials_path: Path | str) -> None:
        self.store = JsonCredentialStore(credentials_path)
        self._wbi_img_key: str = ""
        self._wbi_sub_key: str = ""
        self._wbi_fetched_at: float = 0.0
        self._last_credential_retry_after: int | None = None
        self._last_credential_http_status: int | None = None

    def load_credentials(self) -> BiliCredentials | None:
        raw = self.store.load()
        if not raw:
            return None
        creds = BiliCredentials.from_dict(raw)
        return creds if creds.is_valid() else None

    def save_credentials(self, creds: BiliCredentials) -> None:
        self.store.save(creds.to_dict())

    def set_safe_mode(self, config: Any) -> None:
        """切换运行时安全模式，不改写用户的 `.env` 文件。"""
        set_safe_mode(config)

    def restore_credentials(self, snapshot_path: Path | str) -> None:
        """从受控备份原子恢复凭证文件。"""
        source = Path(snapshot_path)
        if not source.is_file():
            raise FileNotFoundError(source)
        payload = source.read_bytes()
        parent = self.store.path.parent
        parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(
            prefix=f".{self.store.path.name}.", suffix=".restore", dir=str(parent)
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.store.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def build_auth_headers(self) -> dict[str, str]:
        headers = dict(DEFAULT_BILI_HEADERS)
        creds = self.load_credentials()
        if creds is not None:
            headers["Cookie"] = creds.to_cookie_header()
        return headers

    async def generate_qrcode(self, http_client: httpx.AsyncClient) -> tuple[str, str]:
        """调用 B 站 Web 扫码登录接口，返回 `(qrcode_key, scan_url)`。"""
        resp = await http_client.get(_QRCODE_GENERATE_URL, headers=DEFAULT_BILI_HEADERS)
        resp.raise_for_status()
        payload = resp.json()
        if int(payload.get("code", -1)) != 0:
            raise RuntimeError(f"获取扫码二维码失败: {payload.get('message') or payload}")
        data = payload.get("data") or {}
        qrcode_key = str(data.get("qrcode_key") or "").strip()
        scan_url = str(data.get("url") or "").strip()
        if not qrcode_key or not scan_url:
            raise RuntimeError("扫码二维码响应缺少 qrcode_key 或 url")
        return qrcode_key, scan_url

    async def poll_qrcode(
        self,
        http_client: httpx.AsyncClient,
        qrcode_key: str,
    ) -> dict[str, Any]:
        """轮询扫码状态；扫码成功时自动解析凭证并返回 `credentials` 字段。"""
        resp = await http_client.get(
            _QRCODE_POLL_URL,
            params={"qrcode_key": qrcode_key},
            headers=DEFAULT_BILI_HEADERS,
        )
        resp.raise_for_status()
        payload = resp.json()
        data = payload.get("data") or {}
        status_code = int(data.get("code", -1))
        message = str(data.get("message") or "")

        result: dict[str, Any] = {
            "code": status_code,
            "message": message,
            "credentials": None,
        }
        if status_code != 0:
            return result

        # 从 Set-Cookie 与回跳 URL query 中提取凭证
        cookies = dict(resp.cookies)
        redirect_url = str(data.get("url") or "")
        qs = parse_qs(urlparse(redirect_url).query) if redirect_url else {}
        sessdata = cookies.get("SESSDATA") or (qs.get("SESSDATA", [""])[0])
        bili_jct = cookies.get("bili_jct") or (qs.get("bili_jct", [""])[0])
        dede_uid = cookies.get("DedeUserID") or (qs.get("DedeUserID", [""])[0])
        buvid3 = cookies.get("buvid3") or ""
        refresh_token = str(data.get("refresh_token") or "").strip()

        creds = BiliCredentials(
            sessdata=str(sessdata).strip(),
            bili_jct=str(bili_jct).strip(),
            dede_user_id=str(dede_uid).strip(),
            refresh_token=refresh_token,
            buvid3=str(buvid3).strip(),
            updated_at=int(time.time()),
        )
        if not creds.is_valid():
            raise RuntimeError("扫码成功但未能提取完整凭证（SESSDATA / bili_jct / DedeUserID）")
        result["credentials"] = creds
        return result

    async def check_cookie_refresh_needed(self, http_client: httpx.AsyncClient) -> tuple[bool, str]:
        """检测当前凭证是否需要基于 refresh_token 续期。返回 `(needs_refresh, reason)`。"""
        self._last_credential_retry_after = None
        self._last_credential_http_status = None
        creds = self.load_credentials()
        if creds is None:
            return True, "missing_credentials"
        if self.store.is_expired(creds.to_dict()):
            return True, "local_expired"
        try:
            resp = await http_client.get(
                _COOKIE_INFO_URL,
                params={"csrf": creds.bili_jct},
                headers=self.build_auth_headers(),
            )
            if int(resp.status_code) == 429:
                self._last_credential_retry_after = extract_retry_after_seconds(
                    getattr(resp, "headers", None)
                )
                self._last_credential_http_status = 429
                return False, "credential_rate_limited"
            resp.raise_for_status()
            payload = resp.json()
            code = int(payload.get("code", -1))
            if code == 429:
                self._last_credential_retry_after = None
                self._last_credential_http_status = int(resp.status_code)
                return False, "credential_rate_limited"
            if code != 0:
                return True, f"cookie_info_code:{code}"
            data = payload.get("data") or {}
            return bool(data.get("refresh", False)), "ok"
        except httpx.HTTPStatusError as exc:
            if int(exc.response.status_code) == 429:
                self._last_credential_retry_after = extract_retry_after_seconds(
                    getattr(exc.response, "headers", None)
                )
                self._last_credential_http_status = 429
                return False, "credential_rate_limited"
            logger.warning("检测 B 站凭证状态失败: %s", type(exc).__name__)
            return False, f"check_error:{type(exc).__name__.lower()}"
        except Exception as exc:
            logger.warning("检测 B 站凭证状态失败: %s", type(exc).__name__)
            return False, f"check_error:{type(exc).__name__.lower()}"

    async def refresh_credentials(
        self,
        http_client: httpx.AsyncClient,
        *,
        force: bool = False,
    ) -> CredentialRefreshResult:
        """按 refresh_token 续期并仅在响应完整时原子保存新凭证；429 绝不清除或改写凭证文件。"""

        creds = self.load_credentials()
        if creds is None:
            return CredentialRefreshResult(False, "missing_credentials")
        if not force:
            try:
                needed, reason = await self.check_cookie_refresh_needed(http_client)
            except Exception:
                needed, reason = True, "check_error"
            if reason == "credential_rate_limited":
                return CredentialRefreshResult(
                    False,
                    "credential_rate_limited",
                    0,
                    retry_after_seconds=self._last_credential_retry_after,
                    http_status=self._last_credential_http_status,
                )
            if not needed:
                return CredentialRefreshResult(True, "not_needed", 0)
        if not creds.refresh_token:
            return CredentialRefreshResult(False, "missing_refresh_token")
        try:
            resp = await http_client.post(
                _REFRESH_COOKIE_URL,
                data={"refresh_token": creds.refresh_token, "csrf": creds.bili_jct},
                headers=self.build_auth_headers(),
            )
            if int(resp.status_code) == 429:
                retry_after = extract_retry_after_seconds(getattr(resp, "headers", None))
                return CredentialRefreshResult(
                    False,
                    "credential_rate_limited",
                    0,
                    retry_after_seconds=retry_after,
                    http_status=429,
                )
            resp.raise_for_status()
            payload = resp.json()
            code = int(payload.get("code", -1))
            if code == 429:
                return CredentialRefreshResult(
                    False,
                    "credential_rate_limited",
                    0,
                    retry_after_seconds=None,
                    http_status=int(resp.status_code),
                )
            if code != 0:
                return CredentialRefreshResult(
                    False,
                    f"api_rejected:{code}",
                    0,
                    http_status=int(resp.status_code),
                )
            data = payload.get("data") or {}
            cookies = dict(resp.cookies)
            new_creds = BiliCredentials(
                sessdata=str(
                    cookies.get("SESSDATA") or data.get("SESSDATA") or creds.sessdata
                ).strip(),
                bili_jct=str(
                    cookies.get("bili_jct") or data.get("bili_jct") or creds.bili_jct
                ).strip(),
                dede_user_id=str(
                    cookies.get("DedeUserID") or data.get("DedeUserID") or creds.dede_user_id
                ).strip(),
                refresh_token=str(data.get("refresh_token") or creds.refresh_token).strip(),
                buvid3=str(cookies.get("buvid3") or data.get("buvid3") or creds.buvid3).strip(),
                updated_at=int(time.time()),
                expires_at=int(data.get("expires_at") or 0),
            )
            if not new_creds.is_valid():
                return CredentialRefreshResult(False, "invalid_credentials")
            self.save_credentials(new_creds)
            return CredentialRefreshResult(True, "refreshed", int(time.time()))
        except httpx.HTTPStatusError as exc:
            if int(exc.response.status_code) == 429:
                retry_after = extract_retry_after_seconds(getattr(exc.response, "headers", None))
                return CredentialRefreshResult(
                    False,
                    "credential_rate_limited",
                    0,
                    retry_after_seconds=retry_after,
                    http_status=429,
                )
            return CredentialRefreshResult(
                False,
                f"api_rejected:http_status:{exc.response.status_code}",
                0,
                http_status=int(exc.response.status_code),
            )
        except (httpx.HTTPError, TimeoutError):
            return CredentialRefreshResult(False, "network_error")
        except (ValueError, TypeError, KeyError):
            return CredentialRefreshResult(False, "invalid_response")
        except OSError:
            return CredentialRefreshResult(False, "network_error")

    async def get_wbi_keys(
        self,
        http_client: httpx.AsyncClient,
        *,
        force_refresh: bool = False,
        now_ts: float | None = None,
    ) -> tuple[str, str]:
        """获取 WBI `img_key` 与 `sub_key`，默认内存缓存 12 小时。"""
        now = float(now_ts if now_ts is not None else time.time())
        if (
            not force_refresh
            and self._wbi_img_key
            and self._wbi_sub_key
            and (now - self._wbi_fetched_at) < WBI_KEY_TTL_SECONDS
        ):
            return self._wbi_img_key, self._wbi_sub_key

        resp = await http_client.get(_NAV_URL, headers=self.build_auth_headers())
        resp.raise_for_status()
        payload = resp.json()
        wbi_img = (payload.get("data") or {}).get("wbi_img") or {}
        img_key = extract_wbi_key_from_url(str(wbi_img.get("img_url") or ""))
        sub_key = extract_wbi_key_from_url(str(wbi_img.get("sub_url") or ""))
        if not img_key or not sub_key:
            raise RuntimeError("从 /x/web-interface/nav 获取 WBI 密钥失败")

        self._wbi_img_key = img_key
        self._wbi_sub_key = sub_key
        self._wbi_fetched_at = now
        return img_key, sub_key


def set_safe_mode(config: Any) -> None:
    """将 B 站公开互动降级为只读运行态。"""
    for name, value in (
        ("bili_dry_run", True),
        ("bili_comment_mode", "at_only"),
        ("enable_bilibili_adapter", False),
    ):
        if hasattr(config, name):
            setattr(config, name, value)


def restore_credentials(snapshot_path: Path | str, target_path: Path | str | None = None) -> None:
    """在维护窗口内从备份原子恢复凭证，不记录凭证内容。"""
    source = Path(snapshot_path)
    target = Path(target_path) if target_path is not None else source.with_suffix("")
    if not source.is_file():
        raise FileNotFoundError(source)
    payload = source.read_bytes()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".restore", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
