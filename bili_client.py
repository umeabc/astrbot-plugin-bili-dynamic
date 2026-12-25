"""B 站空间动态接口客户端（WBI 签名 + 浏览器指纹 + 风控退避）。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import random
import re
import time
import urllib.parse
from collections import OrderedDict
from typing import Any

try:
    from curl_cffi.requests import AsyncSession as CurlSession

    HAS_CURL_CFFI = True
except ImportError:  # pragma: no cover - 兜底路径
    CurlSession = None  # type: ignore[assignment]
    HAS_CURL_CFFI = False

import httpx

SPACE_FEED_URL = "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
HOME_URL = "https://www.bilibili.com/"

# WBI 签名混淆表（B 站公开 Web 接口规范）
MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 44, 1, 52, 22, 25, 54,
    21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 30, 4,
]

# (curl_cffi impersonate 标识, 对应 Chrome 主版本号)
IMPERSONATE_POOL = [
    ("chrome131", "131"),
    ("chrome124", "124"),
    ("chrome136", "136"),
    ("chrome142", "142"),
]

GPU_RENDERERS = [
    "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)",
    "ANGLE (NVIDIA, NVIDIA GeForce GTX 1650 Direct3D11 vs_5_0 ps_5_0, D3D11)",
    "ANGLE (AMD, AMD Radeon(TM) Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)",
]


class BiliAPIError(RuntimeError):
    def __init__(self, code: int | None, message: str):
        self.code = code
        self.message = message
        super().__init__(f"B 站接口错误 code={code}: {message}")


class RiskControlError(BiliAPIError):
    def __init__(self, message: str = "触发 B 站风控（-352 / 空响应）"):
        super().__init__(-352, message)


def build_default_headers(major: str) -> dict[str, str]:
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )
    return {
        "User-Agent": ua,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": "https://www.bilibili.com",
        "Referer": "https://www.bilibili.com/",
        "sec-ch-ua": (
            f'"Not;A=Brand";v="8", "Chromium";v="{major}", '
            f'"Google Chrome";v="{major}"'
        ),
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-site",
    }


def parse_cookie_string(raw: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in str(raw or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k and v:
            cookies[k] = v
    return cookies


def wbi_sign(params: dict[str, Any], img_key: str, sub_key: str) -> str:
    raw = img_key + sub_key
    mixin_key = "".join(raw[i] for i in MIXIN_KEY_ENC_TAB if i < len(raw))[:32]
    signed: dict[str, str] = {}
    for k, v in sorted(params.items()):
        if v is None:
            continue
        s = re.sub(r"[!'()*]", "", str(v))
        signed[k] = s
    signed["wts"] = str(int(time.time()))
    query = urllib.parse.urlencode(sorted(signed.items()))
    w_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return f"{query}&w_rid={w_rid}"


def extract_uid(value: Any) -> str:
    """从纯数字、UID:xxx 或空间链接中提取 UID。"""
    s = str(value or "").strip()
    if not s:
        return ""
    if s.isdigit():
        return s.lstrip("0") or "0"
    m = re.search(r"space\.bilibili\.com/(\d+)", s)
    if m:
        return m.group(1)
    m = re.search(r"\b(\d{1,20})\b", s)
    return m.group(1) if m else ""


class BiliDynamicClient:
    def __init__(
        self,
        cookie: str = "",
        timeout: float = 20.0,
        log: Any = None,
    ) -> None:
        self.cookie = cookie or ""
        self.timeout = timeout
        self.log = log
        self._session: Any = None
        self._cdn_session: Any = None
        self._imp_index = 0
        self._wbi_keys: tuple[str, str] = ("", "")
        self._wbi_expire = 0.0
        self._last_api_ts = 0.0
        self._api_lock = asyncio.Lock()
        self._cdn_lock = asyncio.Lock()
        self._img_cache: OrderedDict[str, bytes] = OrderedDict()
        self._img_cache_bytes = 0
        self._img_cache_limit = 48 * 1024 * 1024

    def _log(self, level: str, msg: str) -> None:
        if self.log is not None and hasattr(self.log, level):
            getattr(self.log, level)(f"[bili_dynamic] {msg}")

    async def _new_cdn_session(self) -> Any:
        if HAS_CURL_CFFI:
            return CurlSession(impersonate="chrome131")
        return httpx.AsyncClient(timeout=self.timeout, follow_redirects=True)

    async def _get_cdn_session(self) -> Any:
        async with self._cdn_lock:
            if self._cdn_session is None:
                self._cdn_session = await self._new_cdn_session()
            return self._cdn_session

    async def _close_session(self, attr: str) -> None:
        s = getattr(self, attr, None)
        setattr(self, attr, None)
        if s is None:
            return
        try:
            res = s.close() if hasattr(s, "close") else s.aclose()
            if asyncio.iscoroutine(res) or asyncio.isfuture(res):
                await res
        except Exception:
            pass

    async def close(self) -> None:
        await self._close_session("_session")
        await self._close_session("_cdn_session")

    async def _create_session(self) -> Any:
        imp, major = IMPERSONATE_POOL[self._imp_index % len(IMPERSONATE_POOL)]
        self._imp_index += 1
        headers = build_default_headers(major)
        if HAS_CURL_CFFI:
            session = CurlSession(impersonate=imp, timeout=self.timeout)
        else:
            session = httpx.AsyncClient(
                headers=headers, timeout=self.timeout, follow_redirects=True
            )
        self._session = session

        # 先访问首页拿 buvid3 / b_nut（部分接口没有 buvid3 会必现 -352）
        try:
            r = await session.get(
                HOME_URL, headers={**headers, "Referer": HOME_URL}, allow_redirects=True
            )
            _ = getattr(r, "status_code", 200)
        except Exception as exc:
            self._log("warning", f"访问 B 站首页初始化 Cookie 失败：{exc}")

        for k, v in parse_cookie_string(self.cookie).items():
            try:
                session.cookies.set(k, v, domain=".bilibili.com", path="/")
            except TypeError:
                session.cookies.set(k, v)
        return session, headers, imp, major

    async def _get_session(self) -> tuple[Any, dict[str, str]]:
        if self._session is None:
            session, headers, _, _ = await self._create_session()
            return session, headers
        imp_major = IMPERSONATE_POOL[(self._imp_index - 1) % len(IMPERSONATE_POOL)][1]
        return self._session, build_default_headers(imp_major)

    async def _reset_session(self) -> None:
        await self._close_session("_session")
        self._wbi_keys = ("", "")
        self._wbi_expire = 0.0

    async def _get_wbi_keys(
        self, session: Any, headers: dict[str, str], force: bool = False
    ) -> tuple[str, str]:
        if (
            not force
            and self._wbi_keys != ("", "")
            and time.time() < self._wbi_expire
        ):
            return self._wbi_keys
        r = await session.get(NAV_URL, headers=headers, timeout=self.timeout)
        data = r.json()
        wbi = ((data.get("data") or {}).get("wbi_img")) or {}
        img_url = str(wbi.get("img_url") or "")
        sub_url = str(wbi.get("sub_url") or "")
        img_key = img_url.rsplit("/", 1)[-1].split(".")[0] if img_url else ""
        sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0] if sub_url else ""
        if not img_key or not sub_key:
            raise BiliAPIError(data.get("code"), "无法获取 WBI 签名密钥")
        self._wbi_keys = (img_key, sub_key)
        self._wbi_expire = time.time() + 6 * 3600
        return self._wbi_keys

    def _build_feed_params(self, uid: str, offset: str) -> dict[str, str]:
        dm_str = base64.b64encode(random.choice(GPU_RENDERERS).encode()).decode()
        params: dict[str, str] = {
            "platform": "web",
            "features": "itemOpusStyle",
            "web_location": "333.999",
            "host_mid": uid,
            "dm_img_list": "[]",
            "dm_img_str": dm_str,
            "dm_cover_img_str": dm_str,
            "dm_img_inter": json.dumps(
                {"ds": [], "wh": [0, 0, 0], "of": [0, 0, 0]}, separators=(",", ":")
            ),
        }
        if offset:
            params["offset"] = offset
        return params

    async def fetch_user_dynamics(self, uid: str, offset: str = "") -> dict[str, Any]:
        """拉取一个 UP 的空间动态页，返回 ``data``（含 items / has_more / offset）。

        对 -352、HTTP 412 与风控造成的空列表响应做有限重试与会话轮换。
        """
        uid = extract_uid(uid)
        if not uid:
            raise ValueError("无效的 UP 主 UID")

        async with self._api_lock:
            last_exc: Exception | None = None
            risk_hits = 0
            for attempt in range(5):
                # 请求间隔节流，避免多 UP 连续高频请求触发风控
                gap = time.monotonic() - self._last_api_ts
                min_gap = 2.5 + random.uniform(0, 1.2)
                if gap < min_gap:
                    await asyncio.sleep(min_gap - gap)
                self._last_api_ts = time.monotonic()

                session, headers = await self._get_session()
                referer = f"https://space.bilibili.com/{uid}/dynamic"
                req_headers = {**headers, "Referer": referer}
                params = self._build_feed_params(uid, offset)

                try:
                    img_key, sub_key = await self._get_wbi_keys(session, req_headers)
                    query = wbi_sign(params, img_key, sub_key)
                    resp = await session.get(
                        f"{SPACE_FEED_URL}?{query}",
                        headers=req_headers,
                        timeout=self.timeout,
                        allow_redirects=True,
                    )
                    status = int(getattr(resp, "status_code", 0))
                    if status in (403, 412):
                        raise RiskControlError(f"HTTP {status} 风控拦截")
                    body = resp.json()
                    if not isinstance(body, dict):
                        raise BiliAPIError(None, "响应不是 JSON 对象")
                    code = int(body.get("code", -1))

                    if code == 0:
                        data = body.get("data") or {}
                        items = data.get("items") or []
                        if items:
                            return data
                        # B 站限流时常见返回 code=0 但 items=[]；只有确认非风控的空页才在最后一次接受，
                        # 为避免把限流空页误当作“无动态基线”，这里连续 3 次为空则按风控异常抛出。
                        risk_hits += 1
                        self._log(
                            "warning",
                            f"UID {uid} 返回空动态列表（可能是限流空响应），第 {risk_hits} 次确认",
                        )
                        if risk_hits >= 3:
                            raise RiskControlError(
                                f"UID {uid} 连续返回空动态列表（匿名限流或暂无动态；可配置 Cookie 或增大轮询间隔）"
                            )
                        if risk_hits >= 2:
                            await self._reset_session()
                        await asyncio.sleep(5 + attempt * 5 + random.uniform(0, 3))
                        continue

                    if code in (-352, -403):
                        risk_hits += 1
                        self._log(
                            "warning",
                            f"UID {uid} 触发风控 code={code}，准备第 {attempt + 1} 次重试",
                        )
                        if risk_hits >= 2:
                            await self._reset_session()
                        await asyncio.sleep(5 + attempt * 10 + random.uniform(0, 4))
                        continue

                    # 其他业务错误（如 -101 未登录、-400 请求错误）直接抛出，不盲目重试
                    raise BiliAPIError(code, str(body.get("message") or ""))
                except RiskControlError as exc:
                    last_exc = exc
                    if isinstance(exc, RiskControlError) and "连续返回空动态列表" in str(exc):
                        raise
                    risk_hits += 1
                    if risk_hits >= 2:
                        await self._reset_session()
                    await asyncio.sleep(5 + attempt * 10 + random.uniform(0, 4))
                except BiliAPIError:
                    raise
                except Exception as exc:
                    last_exc = exc
                    self._log("warning", f"UID {uid} 请求异常：{exc}，稍后重试")
                    await self._reset_session()
                    await asyncio.sleep(4 + attempt * 6 + random.uniform(0, 3))

            if last_exc:
                raise last_exc
            raise RiskControlError(f"UID {uid} 拉取动态多次被风控，已放弃本轮")

    async def download_image(self, url: str) -> bytes:
        if not url:
            return b""
        cached = self._img_cache.get(url)
        if cached is not None:
            self._img_cache.move_to_end(url)
            return cached

        session = await self._get_cdn_session()
        try:
            r = await session.get(
                url,
                headers={
                    "Referer": "https://www.bilibili.com/",
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                },
                timeout=15,
            )
            if int(getattr(r, "status_code", 0)) != 200:
                return b""
            content = bytes(r.content)
        except Exception:
            return b""

        if content and len(content) <= 20 * 1024 * 1024:
            while (
                self._img_cache_bytes + len(content) > self._img_cache_limit
                and self._img_cache
            ):
                _, old = self._img_cache.popitem(last=False)
                self._img_cache_bytes -= len(old)
            self._img_cache[url] = content
            self._img_cache_bytes += len(content)
        return content
