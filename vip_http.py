# -*- coding: utf-8 -*-
"""请求层：TLS/HTTP2 指纹、浏览器头、代理、Cookie 合并与 TFS 分类。

为什么需要这一层：

- 登录用的是真实 Chrome，取数却用 ``requests``（OpenSSL + HTTP/1.1），
  默认 UA 还写成了 Edge，Server 端一眼就能看出「登录浏览器」和
  「取数客户端」不是同一个东西。
- 唯品会 TFS 会结合 TLS/JA3、HTTP 版本、头顺序、``Origin``/``Sec-Fetch-*``
  、Cookie 与请求节奏做判定。``curl_cffi`` 的 ``impersonate="chrome"``
  能把 TLS/HTTP2/头顺序都伪装成 Chrome；没有安装时自动回退 ``requests``。
- 本模块还负责把响应里的 ``Set-Cookie``（tfs_fp_token 等短周期值）
  合并回当前账号的 cookie 快照，避免长时间运行后 token 过期。

注意：不要在这里伪造 ``tfs_fp_token`` / ``mars_cid`` / ``user_id``；
这些值必须来自登录浏览器的真实 cookie，缺失时抛 ``IdentityMissing``。
"""

from __future__ import annotations

import logging
import os
from urllib.parse import quote

logger = logging.getLogger("vip-http")

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Safari/537.36"
)
DEFAULT_SEC_CH_UA = '"Chromium";v="158", "Google Chrome";v="158", "Not_A Brand";v="24"'


class IdentityMissing(RuntimeError):
    """cookie 里缺少当前账号的身份字段，不能继续发请求。"""


def proxy_url(account: dict, mode: str | None = None) -> str | None:
    """把账号配置里的 proxy 规范成 ``scheme://user:pass@host:port``。"""
    mode = (mode or os.getenv("VIP_PROXY_MODE", "account")).strip().lower()
    if mode == "off":
        return None
    raw = (account or {}).get("proxy")
    if not raw:
        return None
    if isinstance(raw, str):
        server = raw.strip()
        if not server:
            return None
        return server if "://" in server else f"http://{server}"
    if not isinstance(raw, dict):
        return None
    server = str(raw.get("server") or "").strip()
    if not server:
        return None
    if "://" not in server:
        server = f"http://{server}"
    username = raw.get("username")
    password = raw.get("password")
    if username:
        scheme, _, rest = server.partition("://")
        auth = quote(str(username), safe="")
        if password:
            auth += ":" + quote(str(password), safe="")
        return f"{scheme}://{auth}@{rest}"
    return server


def _endpoint_origin(url: str) -> tuple[str, str]:
    """返回该接口在真实页面里的 (Origin, Referer)。"""
    lower = str(url).lower()
    if "rank/rule" in lower or "product/module" in lower:
        return "https://list.vip.com", "https://list.vip.com/"
    return "https://category.vip.com", "https://category.vip.com/"


def _accept_language(account: dict) -> str:
    configured = str((account or {}).get("accept_language") or "").strip()
    if configured:
        return configured
    meta = (account or {}).get("browser_meta") or {}
    languages = meta.get("languages")
    if isinstance(languages, list) and languages:
        parts = []
        for index, language in enumerate(languages):
            language = str(language).strip()
            if not language:
                continue
            parts.append(language if index == 0 else f"{language};q={max(0.1, 1 - index * 0.1):.1f}")
        if parts:
            return ",".join(parts)
    return "zh-CN,zh;q=0.9"


def _client_hints(account: dict) -> tuple[str, str, str]:
    meta = (account or {}).get("browser_meta") or {}
    ua_data = meta.get("ua_data") or {}
    brands = ua_data.get("brands")
    sec_ch_ua = DEFAULT_SEC_CH_UA
    if isinstance(brands, list):
        parts = []
        for brand in brands:
            if not isinstance(brand, dict):
                continue
            name = brand.get("brand")
            version = brand.get("version")
            if name is None or version is None:
                continue
            parts.append(f'"{name}";v="{version}"')
        if parts:
            sec_ch_ua = ", ".join(parts)
    platform = ua_data.get("platform") or "Windows"
    mobile = "?1" if ua_data.get("mobile") else "?0"
    return sec_ch_ua, str(platform), mobile


def build_headers(account: dict, url: str, backend: str) -> dict:
    """按真实 Chrome XHR 的形态构造请求头。

    - curl_cffi 负责 UA / Sec-CH-UA / Accept-Encoding（与它的 TLS 指纹一致），
      这里只补 Origin / Referer / Sec-Fetch / Accept-Language。
    - requests 回退时才显式设置 UA / Client Hints。
    """
    account = account or {}
    origin, referer = _endpoint_origin(url)
    headers = {
        "accept": "application/json, text/plain, */*",
        "accept-language": _accept_language(account),
        "origin": origin,
        "referer": referer,
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-site",
    }
    if backend != "curl_cffi":
        meta = account.get("browser_meta") or {}
        sec_ch_ua, platform, mobile = _client_hints(account)
        headers.update(
            {
                "user-agent": str(meta.get("ua") or DEFAULT_UA),
                "sec-ch-ua": sec_ch_ua,
                "sec-ch-ua-mobile": mobile,
                "sec-ch-ua-platform": f'"{platform}"',
                # requests 只有装了 brotli/zstd 解码器才能处理 br/zstd；
                # 没装却声明支持会导致响应解不开。curl_cffi 路径由它自己设置。
                "accept-encoding": "gzip, deflate",
            }
        )
    return headers


class HTTPClient:
    """按账号复用的 HTTP 会话；优先 curl_cffi，缺失时回退 requests。"""

    def __init__(
        self,
        account: dict,
        backend: str | None = None,
        impersonate: str | None = None,
    ):
        self.account = account or {}
        self.backend = (backend or os.getenv("VIP_HTTP_BACKEND", "curl_cffi")).strip().lower()
        self.impersonate = (impersonate or os.getenv("VIP_IMPERSONATE", "chrome")).strip() or "chrome"
        self.proxy = proxy_url(self.account)
        # 默认不吃 shell 里的 HTTP_PROXY/HTTPS_PROXY：
        # 浏览器没有配代理时是直连，请求层却走环境代理会造成出口 IP 不一致。
        # 需要走环境代理时显式设 VIP_TRUST_ENV_PROXY=1。
        self.trust_env = os.getenv("VIP_TRUST_ENV_PROXY", "0").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        self.session = None
        self._init_session()

    def _init_session(self) -> None:
        if self.backend == "curl_cffi":
            try:
                from curl_cffi import requests as curl_requests

                self.session = curl_requests.Session(
                    impersonate=self.impersonate,
                    trust_env=self.trust_env,
                )
                logger.info(
                    "HTTP 后端：curl_cffi（impersonate=%s，trust_env=%s）%s",
                    self.impersonate,
                    self.trust_env,
                    f"，代理 {self.proxy}" if self.proxy else "",
                )
                return
            except Exception as exc:
                logger.warning("curl_cffi 不可用，回退 requests：%s", exc)
                self.backend = "requests"

        import requests

        self.session = requests.Session()
        self.session.trust_env = self.trust_env
        logger.info(
            "HTTP 后端：requests（TLS 指纹与 Chrome 不一致，建议安装 curl_cffi，"
            "trust_env=%s）%s",
            self.trust_env,
            f"，代理 {self.proxy}" if self.proxy else "",
        )

    def get(
        self,
        url: str,
        params=None,
        cookies=None,
        headers=None,
        timeout: float = 20,
    ):
        kwargs = {
            "params": params,
            "cookies": cookies,
            "headers": headers,
            "timeout": timeout,
            "allow_redirects": True,
        }
        if self.proxy:
            kwargs["proxies"] = {"http": self.proxy, "https": self.proxy}
        return self.session.get(url, **kwargs)

    def close(self) -> None:
        if self.session is None:
            return
        try:
            self.session.close()
        except Exception:
            pass
        self.session = None


def response_cookie_items(response) -> list[tuple[str, str]]:
    """兼容 requests / curl_cffi 的响应 cookie 提取。"""
    jar = getattr(response, "cookies", None)
    if jar is None:
        return []
    items: list[tuple[str, str]] = []
    try:
        if hasattr(jar, "items"):
            for name, value in jar.items():
                if name and value is not None:
                    items.append((str(name), str(value)))
            return items
    except Exception:
        pass
    try:
        for cookie in jar:
            name = getattr(cookie, "name", None)
            value = getattr(cookie, "value", None)
            if name and value is not None:
                items.append((str(name), str(value)))
    except Exception:
        pass
    return items


def merge_response_cookies(cookies: dict, response) -> bool:
    """把响应 Set-Cookie 合并进当前账号快照，返回是否有变化。"""
    changed = False
    for name, value in response_cookie_items(response):
        if cookies.get(name) != value:
            cookies[name] = value
            changed = True
    return changed


def classify_tfs(data) -> str | None:
    """识别 TFS 风控类型：tfs_punish / tfs_captcha / tfs_verify。"""
    if not isinstance(data, dict):
        return None
    message = str(data.get("msg") or "").lower()
    code = data.get("code")
    if code == 11000:
        if "captcha" in message:
            return "tfs_captcha"
        if "verify" in message:
            return "tfs_verify"
        return "tfs_punish"
    if code == 921 or "verify by tfs" in message:
        return "tfs_verify"
    if "forbidden by tfs" in message:
        return "tfs_punish"
    if "captcha by tfs" in message:
        return "tfs_captcha"
    return None


def looks_like_risk_http(status_code: int, text: str) -> bool:
    """HTTP 层面能看出的风控/挑战响应。"""
    if status_code in (403, 412, 920, 921):
        return True
    lower = (text or "").lower()
    return any(
        keyword in lower
        for keyword in (
            "forbidden by tfs",
            "captcha by tfs",
            "verify by tfs",
            "access denied",
            "request blocked",
            "risk control",
        )
    )
