# -*- coding: utf-8 -*-
"""唯品会登录：真实 Chrome 持久化 profile + 拟人行为 + 风控状态机。

相对旧版的关键变化（对应 README「风控与隐蔽性」）：

1. **每账号一个持久化 profile**：``data/profiles/<账号>``。
   设备指纹、mars_cid、tfs_fp_token、localStorage、history 跨会话稳定，
   不再每次登录都变成「全新设备」。
2. **移除自相矛盾的 STEALTH_JS**：真实 Chrome + 正确启动参数
   （``--disable-blink-features=AutomationControlled``、
   ``ignore_default_args=["--enable-automation"]``）即可，
   伪造 plugins / chrome.runtime / permissions 反而会被通用检测识别。
3. **先预热再登录**：访问首页/类目页、滚动、移动鼠标，再从页面「登录」入口进入。
4. **拟人输入/点击/验证码**：贝塞尔鼠标轨迹、对数正态键盘节奏、验证码点击不瞬移。
5. **风控即停**：识别 TFS punish / 强制短信 / 身份核验后立即返回，
   不刷新验证码、不重复提交、不无限重试。
6. **登录结果文件**：``data/login_results/<账号>.json`` 记录状态与退出码，
   主爬虫按状态冷却账号，不再只凭 ``exit 1`` 猜原因。

退出码：
    0 成功 / 2 配置错误 / 10 账号密码错误 / 11 验证码失败 /
    12 TFS punish / 13 需要短信或身份核验 / 14 超时 /
    15 需要人工 / 16 profile 被占用

手动登录（已风控账号、需要短信时强烈建议）：
    set VIP_LOGIN_MODE=manual
    python vip_login.py

自动失败后转人工：
    set VIP_MANUAL_FALLBACK=1
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode

from PIL import Image
from playwright.async_api import async_playwright

from chaojiying import Chaojiying_Client
from vip_login_huadong import slider_verify
import vip_stealth
from vip_stealth import (
    LoginRisk,
    ProfileLocked,
    account_profile_dir,
    business_probe,
    classify_login_state,
    classify_probe,
    collect_browser_meta,
    enter_login,
    human_click,
    human_move,
    human_type,
    launch_account_context,
    log_stealth_state,
    release_profile_lock,
    warm_up,
    write_login_result,
    LOGIN_URL,
    STATUS_EXIT_CODES,
    STRONG_AUTH_COOKIES,
)

try:
    import redis
except ImportError:
    redis = None


SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = SCRIPT_DIR / "data"
COOKIE_DIR = DATA_DIR / "cookies"
SCREENSHOT_DIR = DATA_DIR / "screenshots"
COOKIE_DIR.mkdir(parents=True, exist_ok=True)
SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)

BEIJING_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")


def beijing_log_time(timestamp):
    return datetime.fromtimestamp(timestamp, BEIJING_TZ).timetuple()


logging.Formatter.converter = staticmethod(beijing_log_time)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("vip-login")

COOKIE_FILE = Path(
    os.getenv(
        "VIP_COOKIE_FILE",
        str(COOKIE_DIR / "vip_cookies.json"),
    )
).expanduser().resolve()
STORAGE_FILE = Path(
    os.getenv(
        "VIP_STORAGE_FILE",
        str(COOKIE_DIR / "vip_storage_state.json"),
    )
).expanduser().resolve()
SCREENSHOT_FILE = SCREENSHOT_DIR / "screen_full.png"
CAPTCHA_FILE = SCREENSHOT_DIR / "captcha_with_rule.png"

VIP_USERNAME = os.getenv("VIP_USERNAME", "").strip()
VIP_PASSWORD = os.getenv("VIP_PASSWORD", "")
VIP_ACCOUNT_ID = os.getenv("VIP_ACCOUNT_ID", "").strip() or "default"
CHAOJIYING_USER = os.getenv("CHAOJIYING_USER", "").strip()
CHAOJIYING_PASSWORD = os.getenv("CHAOJIYING_PASSWORD", "")
CHAOJIYING_SOFT_ID = os.getenv("CHAOJIYING_SOFT_ID", "").strip()
FORCE_CAPTCHA = os.getenv("VIP_FORCE_CAPTCHA", "").strip().lower()
LOGIN_MODE = os.getenv("VIP_LOGIN_MODE", "auto").strip().lower()
MANUAL_FALLBACK = os.getenv("VIP_MANUAL_FALLBACK", "0").strip().lower() in (
    "1",
    "true",
    "yes",
)
CAPTCHA_MAX_ATTEMPTS = max(
    1,
    int(os.getenv("VIP_CAPTCHA_MAX_ATTEMPTS", "1")),
)
MANUAL_LOGIN_TIMEOUT = int(os.getenv("VIP_MANUAL_LOGIN_TIMEOUT", "900"))
DEBUG_CAPTCHA = os.getenv("VIP_DEBUG_CAPTCHA", "0").strip().lower() in (
    "1",
    "true",
    "yes",
)
IS_HEADLESS = os.getenv("VIP_HEADLESS", "0").strip().lower() in (
    "1",
    "true",
    "yes",
)

CATEGORY_TAB_URL = (
    "https://mapi-pc.vip.com/vips-mobile/rest/shopping/pc/category/index/get_tab_data/v1"
)

chaojiying = Chaojiying_Client(
    CHAOJIYING_USER,
    CHAOJIYING_PASSWORD,
    CHAOJIYING_SOFT_ID,
)

_redis_conn = None
_redis_checked = False


class CaptchaFailed(RuntimeError):
    """验证码识别/拖动失败。"""


@dataclass
class LoginOutcome:
    status: str
    message: str = ""
    probe: dict | None = None
    page_url: str = ""
    extra: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def write_json_atomic(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def get_redis():
    global _redis_conn, _redis_checked
    if _redis_checked:
        return _redis_conn
    _redis_checked = True

    if redis is None:
        logger.info("未安装 redis 模块，只保存本地 cookies 文件")
        return None

    try:
        connection = redis.Redis(
            host=os.getenv("REDIS_HOST", "127.0.0.1"),
            port=int(os.getenv("REDIS_PORT", "6379")),
            db=int(os.getenv("REDIS_DB", "1")),
            username=os.getenv("REDIS_USERNAME") or None,
            password=os.getenv("REDIS_PASSWORD") or None,
            decode_responses=True,
            socket_connect_timeout=2,
        )
        connection.ping()
        _redis_conn = connection
        logger.info("Redis 已连接")
    except Exception as exc:
        logger.warning("Redis 不可用，只保存本地 cookies 文件：%s", exc)
        _redis_conn = None

    return _redis_conn


def save_cookies(cookies, storage_state, browser_meta, probe=None):
    """按账号保存 cookies 快照；不写跨账号共享的 vip:* 通用键。"""
    payload = {
        "saved_at": time.time(),
        "account_id": VIP_ACCOUNT_ID,
        "user_agent": (browser_meta or {}).get("ua"),
        "user_agent_data": (browser_meta or {}).get("ua_data"),
        "browser_meta": browser_meta or {},
        "probe": probe,
        "cookies": cookies,
    }
    write_json_atomic(COOKIE_FILE, payload)
    logger.info("cookies 已写入本地文件：%s（%s 个）", COOKIE_FILE, len(cookies))

    if storage_state:
        try:
            write_json_atomic(STORAGE_FILE, storage_state)
            logger.info("storage_state 已写入：%s", STORAGE_FILE)
        except Exception as exc:
            logger.warning("storage_state 保存失败，cookies 文件不受影响：%s", exc)

    connection = get_redis()
    if connection is None:
        return

    cookie_str = "; ".join(
        f'{cookie["name"]}={cookie["value"]}'
        for cookie in cookies
        if cookie.get("name") and cookie.get("value") is not None
    )
    prefix = f"vip:{VIP_ACCOUNT_ID or 'default'}"
    try:
        pipe = connection.pipeline()
        pipe.set(f"{prefix}:cookies", json.dumps(cookies, ensure_ascii=False))
        pipe.set(f"{prefix}:cookie_str", cookie_str)
        pipe.set(f"{prefix}:cookies_payload", json.dumps(payload, ensure_ascii=False))
        if storage_state:
            pipe.set(
                f"{prefix}:storage_state",
                json.dumps(storage_state, ensure_ascii=False),
            )
        pipe.execute()
        logger.info("cookies 已同步到 Redis（db=%s）", os.getenv("REDIS_DB", "1"))
    except Exception as exc:
        logger.warning("写入 Redis 失败，本地文件仍然可用：%s", exc)


def screenshot(page, name: str) -> None:
    try:
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        path = SCREENSHOT_DIR / name
        page.screenshot(path=str(path))
        logger.info("截图已保存：%s", path)
    except Exception as exc:
        logger.debug("截图失败：%s", exc)


def _account_from_env() -> dict:
    proxy = None
    raw_proxy = os.getenv("VIP_ACCOUNT_PROXY", "").strip()
    if raw_proxy:
        try:
            proxy = json.loads(raw_proxy)
        except json.JSONDecodeError:
            logger.warning("VIP_ACCOUNT_PROXY 不是合法 JSON，忽略代理配置")
            proxy = None
    return {
        "id": VIP_ACCOUNT_ID,
        "username": VIP_USERNAME,
        "password": VIP_PASSWORD,
        "profile_dir": os.getenv("VIP_PROFILE_DIR", "").strip() or None,
        "proxy": proxy,
        "locale": os.getenv("VIP_LOCALE", "zh-CN"),
        "timezone": os.getenv("VIP_TIMEZONE", "Asia/Shanghai"),
        "accept_language": os.getenv("VIP_ACCEPT_LANGUAGE", "zh-CN,zh;q=0.9"),
    }


def _cookie_dict(cookies) -> dict:
    return {
        item.get("name"): item.get("value")
        for item in cookies
        if item.get("name") and item.get("value") is not None
    }


def _has_strong_auth(cookies) -> bool:
    return any(
        item.get("name") in STRONG_AUTH_COOKIES and item.get("value")
        for item in cookies
    )


def _build_probe_url(cookies: list[dict], browser_meta: dict) -> str:
    cookie_map = _cookie_dict(cookies)
    params = {
        "app_name": "shop_pc",
        "app_version": "4.0",
        "warehouse": "VIP_HZ",
        "fdc_area_id": "104101101",
        "client": "pc",
        "mobile_platform": "1",
        "province_id": "104101",
        "api_key": "70f71280d5d547b2a7bb370a529aeea1",
        "user_id": cookie_map.get("VipRUID") or "",
        "mars_cid": cookie_map.get("mars_cid") or "",
        "wap_consumer": "b",
        "is_default_area": "1",
        "hierarchyId": "117",
        "categoryId": "30074",
        "clientFrom": "PC",
        "net": "wifi",
        "width": str(
            (browser_meta or {}).get("screen_width")
            or (browser_meta or {}).get("inner_width")
            or 1920
        ),
        "height": str(
            (browser_meta or {}).get("screen_height")
            or (browser_meta or {}).get("inner_height")
            or 1080
        ),
        "pcmpWidth": "750",
        "mobile_channel": "nature",
        "functions": "jumper",
        "_": str(int(time.time() * 1000)),
    }
    token = cookie_map.get("tfs_fp_token")
    if token:
        params["tfs_fp_token"] = token
    return f"{CATEGORY_TAB_URL}?{urlencode(params)}"


async def _probe_with_fallback(page, context, cookies, browser_meta) -> dict:
    url = _build_probe_url(cookies, browser_meta)
    result = await business_probe(page, url)
    if int(result.get("status") or 0) != 0:
        return result

    # fetch 被 CORS 拦截时，用新标签页直接打开接口（真实 Chrome 请求）
    try:
        api_page = await context.new_page()
        try:
            await api_page.goto(url, wait_until="domcontentloaded", timeout=30000)
            text = await api_page.evaluate(
                "() => document.body ? document.body.innerText : ''"
            )
        finally:
            await api_page.close()
        data = json.loads(text)
        return {
            "status": 200,
            "code": data.get("code"),
            "msg": data.get("msg"),
            "hasData": bool(data.get("data")),
            "sample": None,
        }
    except Exception as exc:
        logger.warning("业务探针回退失败：%s", exc)
        return result


async def _outcome_from_probe(
    page,
    context,
    cookies,
    probe,
    reason: str,
) -> LoginOutcome:
    status = classify_probe(probe)
    page_url = ""
    try:
        page_url = page.url
    except Exception:
        pass

    # 只要拿到强登录态就保存（探针失败可能是 CORS/网络问题，
    # 不能让一次有效登录白丢）；探针状态单独记录。
    browser_meta = None
    if _has_strong_auth(cookies):
        browser_meta = await collect_browser_meta(page)
        try:
            storage_state = await context.storage_state()
        except Exception as exc:
            logger.warning("获取 storage_state 失败：%s", exc)
            storage_state = None
        save_cookies(cookies, storage_state, browser_meta, probe)

    if status == "ok":
        logger.info("登录成功，cookies 数量：%s", len(cookies))
        return LoginOutcome(
            "ok",
            reason,
            probe=probe,
            page_url=page_url,
            extra={"browser_meta": browser_meta or {}},
        )

    # 探针失败不等于登录失败：fetch 可能被 CORS 拦截、接口页可能被重定向。
    # 只要已经拿到强登录态，就按登录成功处理，由主程序的 verify_data_access
    # 用 curl_cffi 再验证一次；真正的 TFS 会在那里被硬停。
    if status == "error" and _has_strong_auth(cookies):
        logger.warning(
            "业务探针不可用（%s），但已拿到强登录态；登录按成功处理，"
            "交由主程序再次验证",
            probe,
        )
        return LoginOutcome(
            "ok",
            f"{reason}；业务探针不可用，交由主程序验证",
            probe=probe,
            page_url=page_url,
            extra={"browser_meta": browser_meta or {}},
        )

    if status in ("tfs_punish", "tfs_captcha", "tfs_verify"):
        logger.error("登录后业务接口仍被风控：%s（probe=%s）", reason, probe)
        return LoginOutcome(status, reason, probe=probe, page_url=page_url)

    logger.error("登录后业务探针失败（%s）：%s", reason, probe)
    return LoginOutcome("timeout", f"{reason}；业务探针失败", probe=probe, page_url=page_url)


# ---------------------------------------------------------------------------
# 登录表单 / 验证码
# ---------------------------------------------------------------------------
async def fill_login_form(page) -> None:
    """切到账号密码登录 tab，拟人输入账号密码并勾选协议。"""
    tab = page.locator('[data-current-item="form"]')
    await tab.wait_for(state="visible", timeout=20000)
    await human_click(page, tab.first)

    username = page.locator("input#J_login_name")
    password = page.locator("input#J_login_pwd")
    await username.wait_for(state="visible", timeout=15000)
    await human_type(page, username, VIP_USERNAME)
    await page.wait_for_timeout(250)
    await human_type(page, password, VIP_PASSWORD)

    try:
        agree = page.locator("#J_login_agree")
        if not await agree.is_checked():
            await human_click(page, page.locator('label[for="J_login_agree"]').first)
    except Exception:
        try:
            await human_click(
                page,
                page.locator(
                    '//*[@id="J_login_form"]/div[6]/div[1]/div[1]/label'
                ).first,
            )
        except Exception as exc:
            logger.warning("勾选协议失败：%s", exc)


async def detect_captcha_type(page, context, timeout=25.0):
    """提交后判断：slider / click / none / tfs_punish / tfs_verify / sms_required / None。"""
    if FORCE_CAPTCHA in ("slider", "click"):
        logger.warning("VIP_FORCE_CAPTCHA=%s，强制使用该验证码方案", FORCE_CAPTCHA)
        return FORCE_CAPTCHA

    deadline = time.time() + timeout
    qimg_seen_at = None
    while time.time() < deadline:
        state = await classify_login_state(page, context)
        if state in ("tfs_punish", "tfs_verify", "sms_required"):
            return state
        if state == "captcha_slider":
            return "slider"
        if state == "captcha_click":
            now = time.time()
            if qimg_seen_at is None:
                qimg_seen_at = now
            elif now - qimg_seen_at >= 3.0:
                return "click"
        else:
            qimg_seen_at = None
        if state == "ok" and "passport.vip.com" not in page.url:
            return "none"
        await page.wait_for_timeout(500)
    return None


async def _form_error_text(page) -> str:
    try:
        return await page.evaluate(
            "() => [...document.querySelectorAll('.J_form_tip')]"
            ".map(e => (e.textContent || '').trim()).filter(Boolean).join(' | ')"
        )
    except Exception:
        return ""


async def handle_slider_captcha(page, context, captcha_images):
    """滑块验证码：悬停展开 -> 识别缺口 -> 单次拟人拖动。"""
    logger.info("检测到【滑动验证码】，开始自动识别……")

    try:
        await page.locator('[class*="vipsc_rslider_track"]').wait_for(
            state="attached", timeout=20000
        )
    except Exception:
        pass

    rect = await page.evaluate(
        """() => {
            const t = document.querySelector('[class*="vipsc_rslider_track"]');
            const r = t && t.getBoundingClientRect();
            return r ? [r.left, r.top, r.width, r.height] : null;
        }"""
    )
    if rect:
        tx, ty = rect[0] + 40, rect[1] + rect[3] / 2
        await human_move(page, tx - 120, ty - 80)
        await page.wait_for_timeout(300)
        await human_move(page, tx, ty)
        logger.info("已悬停滑块条，展开图片区")
        await page.wait_for_timeout(1200)

    try:
        await page.wait_for_selector(
            'img[class*="vipsc_rslider_puzzle"]',
            state="attached",
            timeout=30000,
        )
    except Exception as exc:
        raise CaptchaFailed(f"等待滑块元素超时：{exc}") from exc

    try:
        await page.wait_for_function(
            """() => {
                const pz = document.querySelector('img[class*="vipsc_rslider_puzzle"]');
                return !!(pz && pz.src && pz.complete && pz.naturalWidth > 0);
            }""",
            timeout=60000,
        )
        logger.info("验证码图片已加载")
    except Exception:
        logger.warning("验证码图片加载状态未确认，继续尝试识别")
    await page.wait_for_timeout(600)

    passed = await slider_verify(
        page,
        captcha_images,
        max_attempts=CAPTCHA_MAX_ATTEMPTS,
    )
    if not passed:
        raise CaptchaFailed("滑动验证码自动识别未通过（不刷新、不重试）")
    logger.info("滑动验证码通过")

    state = await classify_login_state(page, context)
    if state in ("tfs_punish", "tfs_verify", "sms_required"):
        raise LoginRisk(state, f"验证码通过后出现风控：{state}")

    # 部分场景 SDK 不会自动提交，仍停留在登录页时补一次点击
    await page.wait_for_timeout(1200)
    if "passport.vip.com" in page.url:
        try:
            await human_click(page, page.locator("button#J_login_submit").first)
            logger.info("已再次点击登录")
        except Exception as exc:
            logger.debug("再次点击登录失败（可能已自动提交）：%s", exc)


async def handle_click_captcha(page, context):
    """点选验证码：超级鹰识别 -> 拟人逐点点击。"""
    if not (CHAOJIYING_USER and CHAOJIYING_PASSWORD and CHAOJIYING_SOFT_ID):
        raise CaptchaFailed(
            "未配置超级鹰账号，无法处理点选验证码："
            "请设置 CHAOJIYING_USER / CHAOJIYING_PASSWORD / CHAOJIYING_SOFT_ID"
        )
    logger.info("检测到【点选验证码】，使用超级鹰识别……")

    trigger = page.locator("img.vipsc_qimg")
    await trigger.wait_for(state="visible", timeout=20000)
    trigger_box = await trigger.first.bounding_box()
    if trigger_box:
        await human_move(
            page,
            trigger_box["x"] + trigger_box["width"] / 2,
            trigger_box["y"] + trigger_box["height"] / 2,
        )
    await trigger.first.hover()

    popup = page.locator("div.vipsc_code_pop")
    try:
        await popup.wait_for(state="visible", timeout=15000)
    except Exception as exc:
        state = await classify_login_state(page, context)
        if state in ("tfs_punish", "tfs_verify", "sms_required"):
            raise LoginRisk(state, f"点选弹窗未出现，页面提示：{state}") from exc
        if await page.locator('[class*="vipsc_rslider_track"]').count() > 0:
            logger.warning("点选弹窗未出现，回退到滑动验证码方案")
            await handle_slider_captcha(page, context, [])
            return
        raise CaptchaFailed(f"点选弹窗未出现：{exc}") from exc

    code_img = popup.locator("img.vipsc_code_img")
    await code_img.wait_for(state="visible", timeout=15000)
    try:
        await code_img.evaluate("img => img.decode()")
    except Exception:
        pass

    # 直接对验证码元素截图：不需要改 DOM 样式，也不需要整页裁剪
    try:
        image_bytes = await code_img.screenshot(timeout=15000)
    except Exception as exc:
        raise CaptchaFailed(f"验证码截图失败：{exc}") from exc

    if DEBUG_CAPTCHA:
        CAPTCHA_FILE.write_bytes(image_bytes)
        logger.info("验证码调试图：%s", CAPTCHA_FILE)

    code_box = await code_img.bounding_box()
    if not code_box or not code_box.get("width") or not code_box.get("height"):
        raise CaptchaFailed("验证码区域不可见")

    with Image.open(BytesIO(image_bytes)) as image:
        image_width, image_height = image.size
    scale_x = image_width / float(code_box["width"])
    scale_y = image_height / float(code_box["height"])

    # 打码期间把鼠标停在弹窗图片上，避免 hover 弹窗因鼠标离开而自动隐藏
    await human_move(
        page,
        code_box["x"] + code_box["width"] / 2,
        code_box["y"] + code_box["height"] / 2,
    )
    await page.wait_for_timeout(200)

    # 打码是阻塞网络调用，放到线程里，避免卡住浏览器事件循环
    result = await asyncio.to_thread(chaojiying.PostPic, image_bytes, 9103)
    if str(result.get("err_no")) != "0":
        raise CaptchaFailed(
            f"超级鹰识别失败：{result.get('err_no')} {result.get('err_str')}"
        )

    points = []
    for item in str(result.get("pic_str") or "").split("|"):
        item = item.strip()
        if not item:
            continue
        x_str, y_str = item.split(",")
        points.append((float(x_str), float(y_str)))
    if not points:
        raise CaptchaFailed(f"超级鹰没有返回点击坐标：{result}")

    logger.info("验证码点击顺序：%s", points)
    await page.bring_to_front()
    try:
        if not await popup.first.is_visible():
            raise CaptchaFailed("打码期间验证码弹窗已消失，未点击（不重试）")
    except CaptchaFailed:
        raise
    except Exception:
        pass

    for index, (image_x, image_y) in enumerate(points, start=1):
        click_x = code_box["x"] + image_x / scale_x
        click_y = code_box["y"] + image_y / scale_y
        logger.info(
            "第 %s 次点击：图片坐标=(%s, %s)，页面坐标=(%.1f, %.1f)",
            index,
            image_x,
            image_y,
            click_x,
            click_y,
        )
        await human_move(page, click_x, click_y)
        await page.wait_for_timeout(180)
        await page.mouse.down()
        await page.wait_for_timeout(70)
        await page.mouse.up()
        await page.wait_for_timeout(550)

        state = await classify_login_state(page, context)
        if state in ("tfs_punish", "tfs_verify", "sms_required"):
            raise LoginRisk(state, f"点选验证码过程中出现风控：{state}")

    await page.wait_for_timeout(1800)
    if "passport.vip.com" in page.url:
        try:
            await human_click(page, page.locator("button#J_login_submit").first)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 登录主流程
# ---------------------------------------------------------------------------
# 手动登录阶段只把这些当“硬终止”；短信/身份核验/滑动/点选都交给用户完成。
HARD_PUNISH_TEXT = (
    "Forbidden by TFS",
    "Captcha by TFS",
    "VERIFY by TFS",
    "访问受限",
    "操作过于频繁",
    "账号存在风险",
    "账号异常",
    "限制登录",
    "账号被冻结",
    "存在安全风险",
)


async def _wait_manual_success(page, context, timeout_ms: int) -> str:
    """等待用户在浏览器里完成登录/短信/身份核验。

    与自动登录的 wait_for_login 不同：这里**不会**因为出现短信/核验弹窗就退出，
    否则用户刚准备操作就被脚本判失败。
    """
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        try:
            text = await page.evaluate(
                "() => document.body ? document.body.innerText.slice(0, 20000) : ''"
            )
        except Exception:
            text = ""
        if any(keyword in text for keyword in HARD_PUNISH_TEXT):
            return "tfs_punish"

        try:
            if "passport.vip.com" not in page.url:
                cookies = await context.cookies()
                if _has_strong_auth(cookies):
                    return "ok"
        except Exception:
            pass
        await asyncio.sleep(1.0)
    return "timeout"


async def _manual_flow(
    page,
    context,
    cookies_for_probe,
    reason: str,
) -> LoginOutcome:
    if IS_HEADLESS:
        return LoginOutcome(
            "needs_manual",
            "headless 模式无法人工登录，请设置 VIP_HEADLESS=0",
        )
    if "passport.vip.com" not in page.url:
        try:
            await page.goto(
                LOGIN_URL,
                wait_until="domcontentloaded",
                timeout=60000,
                referer="https://www.vip.com/",
            )
        except Exception as exc:
            logger.warning("打开发登录页失败：%s", exc)

    logger.warning("=" * 70)
    logger.warning("需要人工登录：%s", reason)
    logger.warning(
        "请在弹出的 Chrome 窗口完成登录 / 短信验证 / 扫码，最长等待 %s 秒……",
        MANUAL_LOGIN_TIMEOUT,
    )
    logger.warning("=" * 70)

    state = await _wait_manual_success(
        page,
        context,
        MANUAL_LOGIN_TIMEOUT * 1000,
    )
    if state == "tfs_punish":
        return LoginOutcome(state, "人工登录阶段仍被 TFS 硬风控")
    if state != "ok":
        return LoginOutcome("needs_manual", "等待人工登录超时")

    cookies = await context.cookies()
    if not _has_strong_auth(cookies):
        return LoginOutcome("needs_manual", "人工登录后没有强登录态 cookie")
    browser_meta = await collect_browser_meta(page)
    probe = await _probe_with_fallback(page, context, cookies, browser_meta)
    return await _outcome_from_probe(
        page,
        context,
        cookies,
        probe,
        "人工登录完成",
    )


async def _run_login_flow(page, context, account, captcha_images=None) -> LoginOutcome:
    captcha_images = captcha_images or []
    await log_stealth_state(page)

    first_run = not (account_profile_dir(account) / "Default").exists()
    await warm_up(page, account, first_run=first_run)
    page = await enter_login(page, context)
    await page.bring_to_front()

    # 持久化 profile 可能已经是登录态：先验证，避免重复登录制造风险
    cookies = await context.cookies()
    if _has_strong_auth(cookies) and "passport.vip.com" not in page.url:
        logger.info("profile 已有登录态，直接做业务探针")
        browser_meta = await collect_browser_meta(page)
        probe = await _probe_with_fallback(page, context, cookies, browser_meta)
        return await _outcome_from_probe(
            page,
            context,
            cookies,
            probe,
            "profile 已有登录态",
        )

    if LOGIN_MODE == "manual":
        return await _manual_flow(page, context, cookies, "VIP_LOGIN_MODE=manual")

    logger.info("开始账号密码登录（账号：%s）", VIP_ACCOUNT_ID or VIP_USERNAME)
    await fill_login_form(page)
    await human_click(page, page.locator("button#J_login_submit").first)
    logger.info("已提交登录，等待验证码……")
    await page.wait_for_timeout(1200)

    captcha_type = await detect_captcha_type(page, context)

    form_error = await _form_error_text(page)
    if form_error:
        logger.warning("登录表单提示：%s", form_error)
        if any(keyword in form_error for keyword in ("密码", "账号", "用户名")):
            return LoginOutcome("bad_credentials", form_error)

    if captcha_type in ("tfs_punish", "tfs_verify", "sms_required"):
        screenshot(page, "login_risk.png")
        return LoginOutcome(captcha_type, f"提交后页面提示：{captcha_type}")

    if captcha_type == "slider":
        try:
            await handle_slider_captcha(page, context, captcha_images)
        except LoginRisk as exc:
            screenshot(page, "login_risk.png")
            return LoginOutcome(exc.status, exc.message)
        except CaptchaFailed as exc:
            screenshot(page, "captcha_failed.png")
            return LoginOutcome("captcha_failed", str(exc))
    elif captcha_type == "click":
        try:
            await handle_click_captcha(page, context)
        except LoginRisk as exc:
            screenshot(page, "login_risk.png")
            return LoginOutcome(exc.status, exc.message)
        except CaptchaFailed as exc:
            screenshot(page, "captcha_failed.png")
            return LoginOutcome("captcha_failed", str(exc))
    elif captcha_type == "none":
        logger.info("未出现验证码（可能免验证登录）")
    else:
        logger.warning("未识别出验证码类型，继续等待登录结果……")

    state = await vip_stealth.wait_for_login(page, context)
    if state in ("tfs_punish", "tfs_verify", "sms_required"):
        screenshot(page, "login_risk.png")
        return LoginOutcome(state, f"等待登录时出现风控：{state}")
    if state == "timeout":
        if MANUAL_FALLBACK:
            return await _manual_flow(page, context, cookies, "自动登录超时，转人工")
        screenshot(page, "login_timeout.png")
        return LoginOutcome("timeout", "等待登录超时")

    cookies = await context.cookies()
    if not _has_strong_auth(cookies):
        if MANUAL_FALLBACK:
            return await _manual_flow(page, context, cookies, "缺少强登录态，转人工")
        return LoginOutcome("timeout", "登录后没有拿到强登录态 cookie")

    browser_meta = await collect_browser_meta(page)
    probe = await _probe_with_fallback(page, context, cookies, browser_meta)
    return await _outcome_from_probe(page, context, cookies, probe, "自动登录完成")


async def login_and_save() -> LoginOutcome:
    if not VIP_USERNAME or not VIP_PASSWORD:
        raise SystemExit(
            "缺少登录账号：请通过环境变量 VIP_USERNAME / VIP_PASSWORD 传入"
            "（由 vip_mongo_spider.py 调用时会自动传入）"
        )

    account = _account_from_env()
    logger.info(
        "启动登录浏览器（账号：%s，profile：%s）……",
        VIP_ACCOUNT_ID,
        account_profile_dir(account),
    )

    outcome = LoginOutcome("failure", "登录流程未开始")
    context = None
    lock = None
    playwright = None
    started_at = time.time()

    try:
        playwright = await async_playwright().start()
        context, lock = await launch_account_context(
            playwright,
            account,
            headless=IS_HEADLESS,
        )
        page = context.pages[0] if context.pages else await context.new_page()

        # 缓存验证码图片响应（滑动方案识别时直接复用）
        captcha_images = []

        async def on_response(resp):
            if (
                "captcha-pc.vip.com" not in resp.url
                or "getImage" not in resp.url
            ):
                return
            try:
                body = await resp.body()
            except Exception:
                return
            if not any(item["url"] == resp.url for item in captcha_images):
                captcha_images.append({"url": resp.url, "body": body})

        page.on("response", on_response)
        # 登录入口可能开新标签页：给后续所有页面都挂上验证码图片缓存
        context.on("page", lambda new_page: new_page.on("response", on_response))
        outcome = await _run_login_flow(page, context, account, captcha_images)
    except ProfileLocked as exc:
        logger.error("profile 被占用：%s", exc)
        outcome = LoginOutcome("profile_locked", str(exc))
    except LoginRisk as exc:
        logger.error("登录被风控：%s", exc.message)
        outcome = LoginOutcome(exc.status, exc.message)
    except CaptchaFailed as exc:
        logger.error("验证码失败：%s", exc)
        outcome = LoginOutcome("captcha_failed", str(exc))
    except asyncio.TimeoutError as exc:
        logger.error("登录超时：%s", exc)
        outcome = LoginOutcome("timeout", str(exc))
    except Exception as exc:
        logger.exception("登录流程失败")
        outcome = LoginOutcome("failure", f"{type(exc).__name__}: {exc}")
    finally:
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        release_profile_lock(lock)
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:
                pass
        write_login_result(
            VIP_ACCOUNT_ID,
            {
                "account_id": VIP_ACCOUNT_ID,
                "status": outcome.status,
                "exit_code": STATUS_EXIT_CODES.get(outcome.status, 1),
                "at": time.time(),
                "duration_seconds": round(time.time() - started_at, 1),
                "page_url": outcome.page_url,
                "probe": outcome.probe,
                "message": outcome.message,
                "profile_dir": str(account_profile_dir(account)),
            },
        )

    return outcome


async def test_stealth():
    """只验证浏览器环境，不访问唯品会、不登录。"""
    account = {
        "id": "probe",
        "profile_dir": str(DATA_DIR / "profiles" / "probe"),
    }
    playwright = await async_playwright().start()
    context = None
    lock = None
    try:
        context, lock = await launch_account_context(playwright, account, headless=IS_HEADLESS)
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto("about:blank")
        state = await log_stealth_state(page)
        screenshot_path = SCRIPT_DIR / "stealth_test.png"
        await page.screenshot(path=str(screenshot_path))
        logger.info("navigator.webdriver = %r", state.get("webdriver"))
        logger.info("user_agent = %s", state.get("ua"))
        logger.info("截图已保存：%s", screenshot_path)
    finally:
        if context is not None:
            await context.close()
        release_profile_lock(lock)
        await playwright.stop()


if __name__ == "__main__":
    if "--test-stealth" in sys.argv:
        asyncio.run(test_stealth())
    else:
        result = asyncio.run(login_and_save())
        sys.exit(STATUS_EXIT_CODES.get(result.status, 1))
