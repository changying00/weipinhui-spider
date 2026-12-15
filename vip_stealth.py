# -*- coding: utf-8 -*-
"""唯品会自动化：持久化浏览器身份 + 拟人交互 + 登录状态识别。

设计原则（与 README 的「风控与隐蔽性」章节对应）：

1. 一个账号一个持久化 Chrome profile（``data/profiles/<账号>``）。
   设备指纹（canvas/WebGL/字体/屏幕）、mars_cid、tfs_fp_token、
   localStorage、history 都跟着 profile 走，同一账号不再每次都是「新设备」。
2. 不伪造 canvas/WebGL/plugins 等原生指纹。真实 Chrome + 正确的启动参数
   比任何 JS 补丁都可信；伪造反而会自相矛盾。
3. 登录前先像普通用户一样逛首页/类目页，再点页面上的「登录」入口。
4. 鼠标轨迹、键盘节奏、滚动、验证码点击都做拟人化。
5. 能识别 TFS punish / 强制短信 / 身份核验，识别后立刻停，不重试。

注意：profile 目录包含登录态，已被 .gitignore 的 ``data/`` 覆盖，不要提交。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import random
import time
from pathlib import Path

from cloakbrowser import (
    CloakBrowserLicenseError,
    launch_async as _cloak_launch_async,
    launch_persistent_context_async as _cloak_launch_persistent_context_async,
)

logger = logging.getLogger("vip-stealth")

PROJECT_ROOT = Path(__file__).resolve().parent
PROFILE_ROOT = Path(
    os.getenv("VIP_PROFILE_ROOT", str(PROJECT_ROOT / "data" / "profiles"))
).expanduser()
RUN_DIR = PROJECT_ROOT / "run"
LOGIN_RESULT_DIR = PROJECT_ROOT / "data" / "login_results"

LOGIN_URL = os.getenv(
    "VIP_LOGIN_URL",
    "https://passport.vip.com/login?src=https%3A%2F%2Fwww.vip.com%2F",
)

# 强登录态：只用短周期、与本次登录强相关的 cookie 判成功。
# VipRUID 之类的长期 cookie 不能作为「已登录」依据。
STRONG_AUTH_COOKIES = {"PASSPORT_ACCESS_TOKEN", "VipLID"}

RISK_STATES = {"tfs_punish", "tfs_verify", "sms_required"}
CAPTCHA_STATES = {"slider", "click"}

# 登录结果状态 -> 退出码（vip_mongo_spider.py 据此决定冷却策略）
EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2
EXIT_BAD_CREDENTIALS = 10
EXIT_CAPTCHA_FAILED = 11
EXIT_TFS_PUNISH = 12
EXIT_VERIFY = 13
EXIT_TIMEOUT = 14
EXIT_NEEDS_MANUAL = 15
EXIT_PROFILE_LOCKED = 16

STATUS_EXIT_CODES = {
    "ok": EXIT_OK,
    "failure": EXIT_FAILURE,
    "config_error": EXIT_CONFIG,
    "bad_credentials": EXIT_BAD_CREDENTIALS,
    "captcha_failed": EXIT_CAPTCHA_FAILED,
    "tfs_punish": EXIT_TFS_PUNISH,
    "tfs_captcha": EXIT_TFS_PUNISH,
    "tfs_verify": EXIT_VERIFY,
    "sms_required": EXIT_VERIFY,
    "timeout": EXIT_TIMEOUT,
    "network_error": EXIT_TIMEOUT,
    "needs_manual": EXIT_NEEDS_MANUAL,
    "profile_locked": EXIT_PROFILE_LOCKED,
}

_MOUSE_STATE: dict[int, tuple[float, float]] = {}


class ProfileLocked(RuntimeError):
    """同一个 profile 已有浏览器在运行。"""


class LoginRisk(RuntimeError):
    """登录阶段检测到 TFS 风控/短信核验。"""

    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------------------------------------------------------------------------
# profile / proxy
# ---------------------------------------------------------------------------
def _safe_name(value: str) -> str:
    keep = []
    for char in str(value):
        keep.append(char if (char.isalnum() or char in "-_.") else "_")
    return "".join(keep) or "default"


def account_profile_dir(account: dict) -> Path:
    """账号的持久化 profile 目录。优先取环境变量，其次账号配置。"""
    env_dir = os.getenv("VIP_PROFILE_DIR", "").strip()
    if env_dir:
        path = Path(env_dir)
    elif account.get("profile_dir"):
        path = Path(str(account["profile_dir"]))
    else:
        path = PROFILE_ROOT / _safe_name(account.get("id") or "default")
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.expanduser().resolve()


def account_proxy(account: dict) -> dict | None:
    """返回 Playwright 需要的 proxy 配置；没有配置/关闭时返回 None。"""
    if os.getenv("VIP_PROXY_MODE", "account").strip().lower() == "off":
        return None
    raw = account.get("proxy")
    if not raw:
        return None
    if isinstance(raw, str):
        raw = {"server": raw}
    if not isinstance(raw, dict) or not raw.get("server"):
        return None
    proxy = {"server": str(raw["server"])}
    for key in ("username", "password", "bypass"):
        if raw.get(key):
            proxy[key] = str(raw[key])
    return proxy


def acquire_profile_lock(account_id: str, timeout: float | None = None):
    """profile 级文件锁，避免两个 Chrome 抢同一个 user_data_dir。"""
    try:
        import msvcrt
    except ImportError:
        msvcrt = None
    try:
        import fcntl
    except ImportError:
        fcntl = None

    RUN_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = RUN_DIR / f"profile_{_safe_name(account_id)}.lock"
    handle = open(lock_path, "a+", encoding="utf-8")
    deadline = time.time() + (
        timeout
        if timeout is not None
        else float(os.getenv("VIP_PROFILE_LOCK_WAIT_SECONDS", "30"))
    )

    while True:
        try:
            handle.seek(0)
            handle.write("0")
            handle.flush()
            handle.seek(0)
            if msvcrt is not None:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            elif fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            handle.seek(0)
            handle.truncate()
            handle.write(str(os.getpid()))
            handle.flush()
            return handle
        except OSError as exc:
            if time.time() >= deadline:
                handle.close()
                raise ProfileLocked(
                    f"profile {account_id} 正被另一个 Chrome 使用"
                    f"（锁文件 {lock_path}），请先关闭对应浏览器"
                ) from exc
            time.sleep(1.0)


def release_profile_lock(handle) -> None:
    if handle is None:
        return
    try:
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    except Exception:
        pass
    try:
        handle.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 浏览器启动（CloakBrowser 驱动）
# ---------------------------------------------------------------------------
def _is_headless_default() -> bool:
    return os.getenv("VIP_HEADLESS", "0").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _is_humanize_default() -> bool:
    return os.getenv("VIP_CLOAK_HUMANIZE", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )


def _human_preset_default() -> str:
    preset = os.getenv("VIP_CLOAK_HUMAN_PRESET", "careful").strip().lower()
    return preset if preset in ("default", "careful") else "careful"


def _is_geoip_enabled(account: dict | None = None) -> bool:
    if isinstance(account, dict) and account.get("geoip") is not None:
        return bool(account.get("geoip"))
    return os.getenv("VIP_CLOAK_GEOIP", "0").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def cloakbrowser_license_key(account: dict | None = None) -> str | None:
    """解析 CloakBrowser license key：账号配置 > 环境变量 > ~/.cloakbrowser/license.key。"""
    if isinstance(account, dict):
        key = str(account.get("cloakbrowser_license_key") or "").strip()
        if key:
            return key
    env_key = os.getenv("CLOAKBROWSER_LICENSE_KEY", "").strip()
    return env_key or None


def _cloak_extra_args(proxy) -> list[str]:
    args = [
        "--no-first-run",
        "--no-default-browser-check",
    ]
    window_size = os.getenv("VIP_WINDOW_SIZE", "").strip()
    if window_size:
        args.append(f"--window-size={window_size}")
    if proxy:
        args.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    return args


async def launch_cloak_browser(
    headless: bool | None = None,
    proxy=None,
    locale: str | None = "zh-CN",
    timezone: str | None = "Asia/Shanghai",
    geoip: bool | None = None,
    humanize: bool | None = None,
    human_preset: str | None = None,
    license_key: str | None = None,
    args: list[str] | None = None,
):
    """通过 CloakBrowser 启动非持久化 stealth 浏览器（适用于探测/测试脚本）。"""
    if headless is None:
        headless = _is_headless_default()
    if humanize is None:
        humanize = _is_humanize_default()
    if human_preset is None:
        human_preset = _human_preset_default()
    if geoip is None:
        geoip = _is_geoip_enabled()
    resolved_key = license_key or cloakbrowser_license_key()

    extra_args = list(args) if args is not None else _cloak_extra_args(proxy)
    return await _cloak_launch_async(
        license_key=resolved_key,
        headless=headless,
        proxy=proxy,
        geoip=geoip,
        locale=locale,
        timezone=timezone,
        humanize=humanize,
        human_preset=human_preset,
        args=extra_args,
    )


async def launch_account_context(account: dict, headless=None):
    """使用 CloakBrowser 启动该账号的持久化浏览器上下文。

    返回 ``(context, lock_handle)``。context 关闭后会自动停止内部 Playwright，
    调用方仍须执行 ``release_profile_lock(lock)``。
    """
    profile_dir = account_profile_dir(account)
    profile_dir.mkdir(parents=True, exist_ok=True)
    lock = acquire_profile_lock(account.get("id") or "default")

    if headless is None:
        headless = _is_headless_default()

    proxy = account_proxy(account)
    geoip = _is_geoip_enabled(account)
    humanize = _is_humanize_default()
    human_preset = _human_preset_default()
    license_key = cloakbrowser_license_key(account)

    # 开启 geoip 且账号未显式指定 locale/timezone 时，交由 CloakBrowser 按代理出口自动对齐
    raw_locale = account.get("locale")
    raw_timezone = account.get("timezone")
    locale = raw_locale if raw_locale else (None if geoip else "zh-CN")
    timezone = raw_timezone if raw_timezone else (None if geoip else "Asia/Shanghai")

    args = _cloak_extra_args(proxy)

    try:
        context = await _cloak_launch_persistent_context_async(
            user_data_dir=str(profile_dir),
            license_key=license_key,
            headless=headless,
            proxy=proxy,
            geoip=geoip,
            locale=locale,
            timezone=timezone,
            color_scheme="light",
            humanize=humanize,
            human_preset=human_preset,
            args=args,
            accept_downloads=False,
        )
        return context, lock
    except Exception:
        release_profile_lock(lock)
        raise


async def log_stealth_state(page) -> dict:
    """记录真实浏览器的反检测关键值（不做任何伪造）。"""
    try:
        state = await page.evaluate(
            """() => ({
                webdriver: navigator.webdriver,
                ua: navigator.userAgent,
                languages: navigator.languages,
                timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
                pluginsIsArray: Array.isArray(navigator.plugins),
                pluginsLength: navigator.plugins ? navigator.plugins.length : -1,
                chromeObject: !!window.chrome,
                chromeRuntime: !!(window.chrome && window.chrome.runtime),
                screen: [screen.width, screen.height],
                inner: [window.innerWidth, window.innerHeight],
                outer: [window.outerWidth, window.outerHeight],
                dpr: window.devicePixelRatio,
            })"""
        )
    except Exception as exc:
        logger.warning("读取浏览器指纹状态失败：%s", exc)
        return {}
    logger.info(
        "浏览器环境：webdriver=%r, plugins=%s, chrome.runtime=%s, "
        "language=%s, timezone=%s, screen=%s, inner=%s, outer=%s",
        state.get("webdriver"),
        state.get("pluginsLength"),
        state.get("chromeRuntime"),
        state.get("languages"),
        state.get("timezone"),
        state.get("screen"),
        state.get("inner"),
        state.get("outer"),
    )
    return state


# ---------------------------------------------------------------------------
# 拟人操作
# ---------------------------------------------------------------------------
def _is_cloak_humanized(page) -> bool:
    """CloakBrowser humanize=True 会在 page 上挂载 _original 原始方法集。"""
    return hasattr(page, "_original")


async def _pause(page, low_ms: int, high_ms: int) -> None:
    await page.wait_for_timeout(random.randint(low_ms, high_ms))


def _bezier(p0, p1, p2, p3, t):
    inv = 1.0 - t
    x = (
        inv**3 * p0[0]
        + 3 * inv**2 * t * p1[0]
        + 3 * inv * t**2 * p2[0]
        + t**3 * p3[0]
    )
    y = (
        inv**3 * p0[1]
        + 3 * inv**2 * t * p1[1]
        + 3 * inv * t**2 * p2[1]
        + t**3 * p3[1]
    )
    return x, y


async def human_move(page, x: float, y: float) -> None:
    """从上一位置沿贝塞尔曲线移动到 (x, y)，带轻微抖动和变速。"""
    key = id(page)
    # CloakBrowser humanize=True 已接管 page.mouse.move，直接交由其拟人引擎处理，避免双重嵌套轨迹
    if _is_cloak_humanized(page):
        await page.mouse.move(x, y)
        _MOUSE_STATE[key] = (x, y)
        return
    start = _MOUSE_STATE.get(
        key,
        (
            random.uniform(60, 260),
            random.uniform(60, 220),
        ),
    )
    dx, dy = x - start[0], y - start[1]
    dist = math.hypot(dx, dy)

    # 控制点：垂直于位移方向偏移，模拟人的手腕弧度
    if dist < 1:
        await page.mouse.move(x, y)
        _MOUSE_STATE[key] = (x, y)
        return
    nx, ny = -dy / dist, dx / dist
    bend1 = random.uniform(0.08, 0.22) * dist
    bend2 = random.uniform(-0.10, 0.18) * dist
    p1 = (
        start[0] + dx * 0.30 + nx * bend1,
        start[1] + dy * 0.30 + ny * bend1,
    )
    p2 = (
        start[0] + dx * 0.72 + nx * bend2,
        start[1] + dy * 0.72 + ny * bend2,
    )

    steps = max(12, min(60, int(dist / random.uniform(8, 16))))
    duration = random.uniform(0.28, 0.95)
    for index in range(1, steps + 1):
        t = index / steps
        # slow-in / slow-out
        eased = t * t * (3 - 2 * t)
        px, py = _bezier(start, p1, p2, (x, y), eased)
        jitter = 0.8 if index < steps else 0.0
        await page.mouse.move(
            px + random.uniform(-jitter, jitter),
            py + random.uniform(-jitter, jitter),
        )
        await asyncio.sleep(max(0.004, duration / steps + random.uniform(-0.003, 0.004)))

    _MOUSE_STATE[key] = (x, y)
    # 长距离移动后偶尔再微调一下
    if dist > 180 and random.random() < 0.35:
        await asyncio.sleep(random.uniform(0.04, 0.12))
        await page.mouse.move(x, y)


async def human_click(page, locator, timeout: int = 15000) -> None:
    """移动到元素内部随机点再点击，避免 Playwright 的瞬移点击。"""
    try:
        await locator.scroll_into_view_if_needed(timeout=timeout)
    except Exception:
        pass
    box = await locator.bounding_box(timeout=timeout)
    if box is None:
        raise RuntimeError("元素不可见，无法点击")
    x = box["x"] + box["width"] * random.uniform(0.28, 0.72)
    y = box["y"] + box["height"] * random.uniform(0.30, 0.70)
    await human_move(page, x, y)
    await _pause(page, 70, 220)
    await page.mouse.down()
    await _pause(page, 55, 150)
    await page.mouse.up()
    await _pause(page, 120, 380)


async def human_type(page, locator, text: str) -> None:
    """逐字符输入，对数正态节奏，偶尔停顿；不模拟错字，避免账号锁定。"""
    await human_click(page, locator)
    await _pause(page, 150, 420)
    raw_type = page._original.keyboard_type if _is_cloak_humanized(page) else page.keyboard.type
    for char in str(text):
        await raw_type(char)
        delay = min(0.55, max(0.04, random.lognormvariate(math.log(0.11), 0.45)))
        await asyncio.sleep(delay)
        if random.random() < 0.045:
            await asyncio.sleep(random.uniform(0.3, 0.9))


async def human_scroll(page, times: int | None = None) -> None:
    times = times or random.randint(1, 3)
    for _ in range(times):
        delta = random.choice((1, -1)) * random.randint(180, 620)
        await page.mouse.wheel(0, delta)
        await _pause(page, 280, 900)
        if random.random() < 0.25:
            viewport = page.viewport_size or {"width": 1280, "height": 720}
            await human_move(
                page,
                random.uniform(80, viewport["width"] - 80),
                random.uniform(120, viewport["height"] - 120),
            )


# ---------------------------------------------------------------------------
# 预热 / 登录入口 / 状态识别
# ---------------------------------------------------------------------------
async def warm_up(page, account: dict, first_run: bool = False) -> None:
    """像普通用户一样访问站点，给 vfp 留下真实的浏览/鼠标/滚动历史。"""
    if os.getenv("VIP_WARMUP", "1").strip().lower() in ("0", "false", "no"):
        logger.info("VIP_WARMUP=0，跳过站点预热")
        return

    if first_run:
        total = random.uniform(
            float(os.getenv("VIP_WARMUP_FIRST_RUN_MIN_SECONDS", "60")),
            float(os.getenv("VIP_WARMUP_FIRST_RUN_MAX_SECONDS", "150")),
        )
    else:
        total = random.uniform(
            float(os.getenv("VIP_WARMUP_MIN_SECONDS", "30")),
            float(os.getenv("VIP_WARMUP_MAX_SECONDS", "90")),
        )
    deadline = time.time() + total
    logger.info("站点预热开始（目标 %.0f 秒，首次=%s）", total, first_run)

    pages = ["https://www.vip.com/", "https://category.vip.com/"]
    for url in pages:
        if time.time() >= deadline:
            break
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            logger.warning("预热访问 %s 失败：%s", url, exc)
            continue
        await _pause(page, 1800, 4200)
        await human_move(
            page,
            random.uniform(120, 900),
            random.uniform(160, 600),
        )
        await human_scroll(page, random.randint(1, 3))
        await _pause(page, 1200, 3200)

    # 回到首页，方便从页面入口点「登录」
    try:
        await page.goto("https://www.vip.com/", wait_until="domcontentloaded", timeout=60000)
        await _pause(page, 1000, 2400)
    except Exception:
        pass
    logger.info("站点预热结束")


async def enter_login(page, context, login_url: str = LOGIN_URL):
    """优先点击页面「登录」入口；失败才直接打开干净的登录 URL。"""
    candidates = [
        "a[href*='passport.vip.com/login']",
        "a[href*='passport.vip.com']",
        "a:has-text('登录')",
        "[class*='login'] a",
        "[class*='login-entry']",
    ]
    for selector in candidates:
        try:
            locator = page.locator(selector).first
            if await locator.count() == 0:
                continue
            if not await locator.is_visible():
                continue
            pages_before = {id(item) for item in context.pages}
            await human_click(page, locator, timeout=8000)
            await _pause(page, 900, 2200)
            new_pages = [item for item in context.pages if id(item) not in pages_before]
            target = new_pages[-1] if new_pages else page
            if "passport.vip.com" in target.url:
                logger.info("已从页面登录入口进入登录页")
                return target
        except Exception as exc:
            logger.debug("登录入口 %s 不可用：%s", selector, exc)

    logger.info("页面入口不可用，直接打开登录 URL")
    await page.goto(
        login_url,
        wait_until="domcontentloaded",
        timeout=60000,
        referer="https://www.vip.com/",
    )
    return page


_RISK_URL_MARKERS = (
    "tfs_url=",
    "st_name=mst_tfs_punish_login",
    "isAccountCancelled=true",
    "isSetPasswordAfterChallenge=true",
    "mlogin.vip.com",
    "safe.vip.com",
)

_RISK_SELECTORS = (
    ".tfs-verify-entry-mask",
    ".tfs-verify-mask",
    ".tfs-verify-dialog",
    ".tfs-verify-entry-dialog",
    "#J_risktips",
    ".u-risk-dialog",
    ".u-login-challenge-dialog",
    "#J_verify_sms_component",
    "iframe[src*='tfs-id-verification']",
)

_RISK_TEXT = (
    "Forbidden by TFS",
    "Captcha by TFS",
    "VERIFY by TFS",
    "操作过于频繁",
    "访问受限",
    "账号存在风险",
    "账号异常",
    "限制登录",
    "账号被冻结",
    "存在安全风险",
)


async def classify_login_state(page, context) -> str:
    """返回 ok / tfs_punish / tfs_verify / sms_required / captcha_slider /
    captcha_click / login_page / unknown。"""
    try:
        url = page.url
    except Exception:
        return "unknown"

    for marker in _RISK_URL_MARKERS:
        if marker in url:
            return "tfs_punish"

    try:
        for selector in _RISK_SELECTORS:
            locator = page.locator(selector)
            if await locator.count() == 0:
                continue
            try:
                if await locator.first.is_visible(timeout=600):
                    return "sms_required" if "sms" in selector else "tfs_verify"
            except Exception:
                continue
    except Exception:
        pass

    try:
        text = await page.evaluate(
            "() => document.body ? document.body.innerText.slice(0, 20000) : ''"
        )
    except Exception:
        text = ""

    for keyword in _RISK_TEXT:
        if keyword in text:
            return "tfs_punish"
    # 注意：不要用整页文本判断“短信验证/安全验证”——正常登录页也有
    # “短信验证登录”tab 和帮助文案，只有可见的 tfs-verify / J_verify_sms 控件才算强制核验。

    try:
        if await page.locator('[class*="vipsc_rslider_track"]').count() > 0:
            return "captcha_slider"
        qimg = page.locator("img.vipsc_qimg")
        if await qimg.count() > 0 and await qimg.first.is_visible():
            return "captcha_click"
    except Exception:
        pass

    if "passport.vip.com" in url:
        return "login_page"
    return "ok"


async def wait_for_login(page, context, timeout_ms: int | None = None) -> str:
    """等待登录完成；优先使用强登录态 cookie，而不是「离开 passport 页」。"""
    timeout_ms = timeout_ms or int(os.getenv("VIP_LOGIN_WAIT_SECONDS", "120")) * 1000
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        state = await classify_login_state(page, context)
        if state in RISK_STATES:
            return state
        if state == "ok" or "passport.vip.com" not in page.url:
            try:
                cookies = await context.cookies()
            except Exception:
                cookies = []
            if any(item.get("name") in STRONG_AUTH_COOKIES for item in cookies):
                return "ok"
        await asyncio.sleep(0.8)
    return "timeout"


async def business_probe(page, url: str) -> dict:
    """在登录后的浏览器里请求一次业务接口，验证「登录成功≠能取数」。"""
    try:
        result = await page.evaluate(
            """async (apiUrl) => {
                try {
                    const response = await fetch(apiUrl, {
                        credentials: 'include',
                        headers: { 'Accept': 'application/json, text/plain, */*' },
                    });
                    const text = await response.text();
                    let data = null;
                    try { data = JSON.parse(text); } catch (e) {}
                    return {
                        status: response.status,
                        code: data ? data.code : null,
                        msg: data ? data.msg : null,
                        hasData: !!(data && data.data),
                        sample: data ? null : text.slice(0, 300),
                    };
                } catch (e) {
                    return { status: 0, code: null, msg: null, hasData: false,
                             sample: String(e) };
                }
            }""",
            url,
        )
    except Exception as exc:
        return {"status": 0, "code": None, "msg": None, "hasData": False, "sample": str(exc)}
    return result or {}


def classify_probe(result: dict) -> str:
    """把探针结果归类为 ok / tfs_punish / tfs_captcha / tfs_verify / auth / error。"""
    if not isinstance(result, dict):
        return "error"
    if int(result.get("status") or 0) == 0:
        return "error"
    code = result.get("code")
    message = str(result.get("msg") or "")
    if code == 11000 or "forbidden by tfs" in message.lower():
        return "tfs_punish"
    if "captcha by tfs" in message.lower():
        return "tfs_captcha"
    if code == 921 or "verify by tfs" in message.lower():
        return "tfs_verify"
    if result.get("hasData"):
        return "ok"
    return "error"


async def collect_browser_meta(page) -> dict:
    """收集与 requests/curl_cffi 对齐所需的浏览器元信息。"""
    try:
        meta = await page.evaluate(
            """() => {
                const uaData = navigator.userAgentData || null;
                return {
                    ua: navigator.userAgent,
                    ua_data: uaData ? {
                        brands: uaData.brands,
                        mobile: uaData.mobile,
                        platform: uaData.platform,
                    } : null,
                    languages: navigator.languages,
                    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
                    screen_width: screen.width,
                    screen_height: screen.height,
                    avail_width: screen.availWidth,
                    avail_height: screen.availHeight,
                    inner_width: window.innerWidth,
                    inner_height: window.innerHeight,
                    outer_width: window.outerWidth,
                    outer_height: window.outerHeight,
                    dpr: window.devicePixelRatio,
                    color_depth: screen.colorDepth,
                    hardware_concurrency: navigator.hardwareConcurrency,
                    device_memory: navigator.deviceMemory || null,
                };
            }"""
        )
    except Exception as exc:
        logger.warning("收集浏览器元信息失败：%s", exc)
        return {}
    return meta or {}


# ---------------------------------------------------------------------------
# 登录结果文件
# ---------------------------------------------------------------------------
def write_login_result(account_id: str, payload: dict) -> None:
    LOGIN_RESULT_DIR.mkdir(parents=True, exist_ok=True)
    path = LOGIN_RESULT_DIR / f"{_safe_name(account_id or 'default')}.json"
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def read_login_result(account_id: str) -> dict | None:
    path = LOGIN_RESULT_DIR / f"{_safe_name(account_id or 'default')}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None
