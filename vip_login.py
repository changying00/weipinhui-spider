# -*- coding: utf-8 -*-
"""
唯品会登录（自动识别验证码类型：滑动 / 点图）+ 反自动化检测 + cookies 存储。

验证码自动选择：
    - 滑动验证码（vipsc_rslider_*）：本地识别缺口，仿真拖动（复用 vip_login_huadong.py）
    - 点选验证码（vipsc_qimg / vipsc_code_pop）：超级鹰打码，按坐标点选

依赖：
    pip install playwright pillow redis ddddocr opencv-python numpy
    python -m playwright install chromium  # 用本机 Chrome 时可以跳过
    chaojiying.py、vip_login_huadong.py 放在本文件同目录

运行：
    python vip_login.py
    python vip_login.py --test-stealth

强制指定验证码方案（调试用，跳过自动识别）：
    VIP_FORCE_CAPTCHA=slider
    VIP_FORCE_CAPTCHA=click

账号信息可以用环境变量覆盖：
    VIP_USERNAME / VIP_PASSWORD / VIP_ACCOUNT_ID
    VIP_COOKIE_FILE / VIP_STORAGE_FILE
    CHAOJIYING_USER / CHAOJIYING_PASSWORD / CHAOJIYING_SOFT_ID
    REDIS_HOST / REDIS_PORT / REDIS_DB / REDIS_USERNAME / REDIS_PASSWORD
    VIP_HEADLESS=1  # 默认 False，登录必须看到浏览器验证码时不要开
"""

import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image
from playwright.async_api import async_playwright

try:
    import redis
except ImportError:
    redis = None


SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(SCRIPT_DIR.parent))

try:
    from chaojiying import Chaojiying_Client
except ImportError as exc:
    raise SystemExit(
        "找不到 chaojiying.py。请把它放在 vip_login.py 同目录或上一级目录。"
    ) from exc

try:
    # 滑动验证码方案：识别 + 拖动（见 vip_login_huadong.py）
    from vip_login_huadong import slider_verify
except ImportError as exc:
    raise SystemExit(
        "找不到 vip_login_huadong.py（滑动验证码方案），请与本文件放在同一目录。"
    ) from exc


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

DATA_DIR = SCRIPT_DIR / "data"
COOKIE_DIR = DATA_DIR / "cookies"
SCREENSHOT_DIR = DATA_DIR / "screenshots"
COOKIE_DIR.mkdir(parents=True, exist_ok=True)
SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)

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
VIP_ACCOUNT_ID = os.getenv("VIP_ACCOUNT_ID", "").strip()
CHAOJIYING_USER = os.getenv("CHAOJIYING_USER", "").strip()
CHAOJIYING_PASSWORD = os.getenv("CHAOJIYING_PASSWORD", "")
CHAOJIYING_SOFT_ID = os.getenv("CHAOJIYING_SOFT_ID", "").strip()
FORCE_CAPTCHA = os.getenv("VIP_FORCE_CAPTCHA", "").strip().lower()

chaojiying = Chaojiying_Client(
    CHAOJIYING_USER,
    CHAOJIYING_PASSWORD,
    CHAOJIYING_SOFT_ID,
)

AUTH_COOKIE_NAMES = {
    "PASSPORT_ACCESS_TOKEN",
    "VipUID",
    "VipRUID",
    "VipLID",
}

LOGIN_URL = (
    "https://passport.vip.com/login?src=https%3A%2F%2Flist.vip.com%2F"
    "autolist.html%3Frule_id%3D52041296%26title%3D%25E7%2582%25B9%25E5%25BF%2583"
    "%25E7%25B3%2595%25E7%2582%25B9%26refer_url%3Dhttps%253A%252F%252Fcategory.vip.com"
    "%252Fhome%26tfs_url%3D%252F%252Fmapi-pc.vip.com%252Fvips-mobile%252Frest"
    "%252Fshopping%252Fpc%252Fproduct%252Flist%252Frank%252Frule%252Fv2"
)

MANUAL_LOGIN_TIMEOUT = int(os.getenv("VIP_MANUAL_LOGIN_TIMEOUT", "600"))


STEALTH_JS = r"""
(() => {
    // 隐藏 webdriver 标志
    try {
        Object.defineProperty(navigator, 'webdriver', {
            get: () => undefined
        });
    } catch (e) {}

    // 模拟 chrome 对象
    try {
        window.chrome = window.chrome || {};
        window.chrome.runtime = window.chrome.runtime || {};
    } catch (e) {}

    // 模拟 plugins
    try {
        Object.defineProperty(navigator, 'plugins', {
            get: () => [1, 2, 3, 4, 5]
        });
    } catch (e) {}

    // 模拟 languages
    try {
        Object.defineProperty(navigator, 'languages', {
            get: () => ['zh-CN', 'zh', 'en']
        });
    } catch (e) {}

    // 修复 permissions
    try {
        const originalQuery = window.navigator.permissions.query;
        window.navigator.permissions.query = (parameters) => (
            parameters.name === 'notifications'
                ? Promise.resolve({ state: Notification.permission })
                : originalQuery(parameters)
        );
    } catch (e) {}
})();
"""


_redis_conn = None
_redis_checked = False


def is_headless():
    return os.getenv("VIP_HEADLESS", "0").strip().lower() in (
        "1",
        "true",
        "yes",
    )


async def create_stealth_page(playwright):
    """创建带反检测的 Chrome 浏览器、上下文和页面。"""
    browser = await playwright.chromium.launch(
        headless=is_headless(),
        channel="chrome",
        args=[
            "--disable-blink-features=AutomationControlled",
            "--disable-infobars",
            "--no-default-browser-check",
        ],
        ignore_default_args=["--enable-automation"],
    )

    try:
        context = await browser.new_context(
            viewport={"width": 1440, "height": 900},
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            color_scheme="light",
            extra_http_headers={"Accept-Language": "zh-CN,zh;q=0.9"},
        )
        await context.add_init_script(STEALTH_JS)
        page = await context.new_page()
        return browser, context, page
    except Exception:
        await browser.close()
        raise


def write_json_atomic(path, data):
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


def save_cookies(cookies, storage_state, user_agent, user_agent_data=None):
    payload = {
        "saved_at": time.time(),
        "account_id": VIP_ACCOUNT_ID,
        "user_agent": user_agent,
        "user_agent_data": user_agent_data,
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
    try:
        pipe = connection.pipeline()
        # 三个账号共用 Redis 时，按账号名区分；同时保留通用的 vip:* 键
        if VIP_ACCOUNT_ID:
            prefix = f"vip:{VIP_ACCOUNT_ID}"
            pipe.set(f"{prefix}:cookies", json.dumps(cookies, ensure_ascii=False))
            pipe.set(f"{prefix}:cookie_str", cookie_str)
            pipe.set(
                f"{prefix}:cookies_payload",
                json.dumps(payload, ensure_ascii=False),
            )
            if storage_state:
                pipe.set(
                    f"{prefix}:storage_state",
                    json.dumps(storage_state, ensure_ascii=False),
                )
        pipe.set("vip:cookies", json.dumps(cookies, ensure_ascii=False))
        pipe.set("vip:cookie_str", cookie_str)
        pipe.set(
            "vip:cookies_payload",
            json.dumps(payload, ensure_ascii=False),
        )
        if storage_state:
            pipe.set(
                "vip:storage_state",
                json.dumps(storage_state, ensure_ascii=False),
            )
        pipe.execute()
        logger.info("cookies 已同步到 Redis（db=%s）", os.getenv("REDIS_DB", "1"))
    except Exception as exc:
        logger.warning("写入 Redis 失败，本地文件仍然可用：%s", exc)


async def wait_for_login(page):
    def left_passport(url):
        return "passport.vip.com" not in str(url)

    try:
        await page.wait_for_url(left_passport, timeout=30000)
        return
    except Exception:
        logger.warning(
            "自动登录没有完成。请在打开的浏览器里手动完成登录，最多等待 %s 秒……",
            MANUAL_LOGIN_TIMEOUT,
        )

    try:
        await page.wait_for_url(
            left_passport,
            timeout=MANUAL_LOGIN_TIMEOUT * 1000,
        )
    except Exception as exc:
        raise RuntimeError(f"登录失败或超时，当前页面：{page.url}") from exc


async def fill_login_form(page):
    """切到账号密码登录 tab，填账号密码并勾选协议。"""
    tab = page.locator('[data-current-item="form"]')
    await tab.wait_for(state="visible", timeout=15000)
    await tab.scroll_into_view_if_needed()
    await tab.click()

    await page.type("input#J_login_name", VIP_USERNAME, delay=100)
    await page.type("input#J_login_pwd", VIP_PASSWORD, delay=100)

    try:
        agree = page.locator("#J_login_agree")
        if not await agree.is_checked():
            await page.locator('label[for="J_login_agree"]').first.click()
    except Exception:
        # 兜底：原来的 XPath
        await page.locator(
            '//*[@id="J_login_form"]/div[6]/div[1]/div[1]/label'
        ).click()


async def detect_captcha_type(page, timeout=25.0):
    """登录提交后判断出现的是哪种验证码：'slider' / 'click' / 'none' / None(超时)

    滑动验证码的元素只在需要挑战时才动态创建（vipsc_rslider_*），
    点选验证码是 vipsc_qimg 悬浮图标 + vipsc_code_pop 弹窗。
    """
    if FORCE_CAPTCHA in ("slider", "click"):
        logger.warning("VIP_FORCE_CAPTCHA=%s，强制使用该验证码方案", FORCE_CAPTCHA)
        return FORCE_CAPTCHA

    deadline = time.time() + timeout
    qimg_seen_at = None
    while time.time() < deadline:
        if "passport.vip.com" not in page.url:
            return "none"

        try:
            if await page.locator('[class*="vipsc_rslider_track"]').count() > 0:
                return "slider"
        except Exception:
            pass

        try:
            qimg = page.locator("img.vipsc_qimg")
            visible = await qimg.count() > 0 and await qimg.first.is_visible()
            if visible:
                # 点选图标可能一开始就在页面上，多观察几秒确认不是滑动验证码
                now = time.time()
                if qimg_seen_at is None:
                    qimg_seen_at = now
                elif now - qimg_seen_at >= 3.0:
                    return "click"
        except Exception:
            pass

        await page.wait_for_timeout(500)
    return None


async def handle_slider_captcha(page, captcha_images):
    """滑块验证码：悬停展开图片区 -> 本地识别缺口 -> 仿真拖动 -> 再次点登录。"""
    logger.info("检测到【滑动验证码】，开始自动识别……")

    try:
        await page.locator('[class*="vipsc_rslider_track"]').wait_for(
            state="attached", timeout=20000
        )
    except Exception:
        pass

    # 悬停滑块条，展开验证码图片区
    rect = await page.evaluate(
        """() => {
            const t = document.querySelector('[class*="vipsc_rslider_track"]');
            const r = t && t.getBoundingClientRect();
            return r ? [r.left, r.top, r.width, r.height] : null;
        }"""
    )
    if rect:
        tx, ty = rect[0] + 40, rect[1] + rect[3] / 2
        await page.mouse.move(tx - 100, ty - 100, steps=8)
        await page.mouse.move(tx, ty, steps=8)
        logger.info("已悬停滑块条，展开图片区")
    await page.wait_for_timeout(1200)

    try:
        await page.wait_for_selector(
            'img[class*="vipsc_rslider_puzzle"]',
            state="attached",
            timeout=30000,
        )
    except Exception as exc:
        raise RuntimeError(f"等待滑块元素超时：{exc}") from exc

    # 等拼图图片真正加载完成（图片服务可能较慢，元素存在不代表图片可用）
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
    await page.wait_for_timeout(500)

    passed = await slider_verify(page, captcha_images)
    if not passed:
        raise RuntimeError("滑动验证码自动识别未通过")
    logger.info("滑动验证码通过")

    # 验证码通过后，再次点击登录提交
    await page.wait_for_timeout(800)
    if "passport.vip.com" in page.url:
        try:
            await page.locator("button#J_login_submit").click(timeout=8000)
            logger.info("已再次点击登录")
        except Exception:
            pass


async def handle_click_captcha(page, captcha_images=None):
    """点选验证码：超级鹰识别 -> 按坐标依次点击 -> 再次点登录。"""
    if not (CHAOJIYING_USER and CHAOJIYING_PASSWORD and CHAOJIYING_SOFT_ID):
        raise RuntimeError(
            "未配置超级鹰账号，无法处理点选验证码："
            "请设置 CHAOJIYING_USER / CHAOJIYING_PASSWORD / CHAOJIYING_SOFT_ID"
        )
    logger.info("检测到【点选验证码】，使用超级鹰识别……")

    # 1. 悬浮，让验证码弹窗出现
    trigger = page.locator("img.vipsc_qimg")
    await trigger.wait_for(state="visible", timeout=15000)
    await trigger.hover()

    popup = page.locator("div.vipsc_code_pop")
    try:
        await popup.wait_for(state="visible", timeout=10000)
    except Exception:
        # 兜底：也许实际是滑动验证码（模板加载较慢导致误判）
        if "passport.vip.com" not in page.url:
            logger.info("页面已离开登录页，视为登录完成")
            return
        if await page.locator('[class*="vipsc_rslider_track"]').count() > 0:
            logger.warning("点选弹窗未出现，检测到滑块元素，回退到滑动验证码方案")
            await handle_slider_captcha(page, captcha_images or [])
            return
        raise

    # 2. 固定弹窗，避免截图时 hover 消失
    await page.add_style_tag(
        content="""
            div.vipsc_code_pop,
            div.vipsc_code_pop.vipsc_d_hide {
                display: block !important;
                visibility: visible !important;
                opacity: 1 !important;
            }
        """
    )
    await popup.evaluate("el => el.classList.remove('vipsc_d_hide')")

    # 3. 等验证码图片加载完成
    code_img = popup.locator("img.vipsc_code_img")
    await code_img.wait_for(state="visible", timeout=15000)
    await code_img.evaluate("img => img.decode()")

    # 4. 获取绿色验证码和规则条的坐标
    code_box = await code_img.bounding_box()
    rule_box = await page.locator(".vipsc_ckinline_box").bounding_box()
    if not code_box or not rule_box:
        raise RuntimeError("验证码区域不可见")

    left = min(code_box["x"], rule_box["x"])
    top = min(code_box["y"], rule_box["y"])
    right = max(
        code_box["x"] + code_box["width"],
        rule_box["x"] + rule_box["width"],
    )
    bottom = max(
        code_box["y"] + code_box["height"],
        rule_box["y"] + rule_box["height"],
    )
    logger.info("验证码区域：%s %s %s %s", left, top, right, bottom)

    # 5. 截整个浏览器视口
    await page.screenshot(path=str(SCREENSHOT_FILE))

    # 6. 从整页截图里裁剪
    viewport_width = await page.evaluate("window.innerWidth")
    viewport_height = await page.evaluate("window.innerHeight")
    with Image.open(SCREENSHOT_FILE) as full:
        scale_x = full.width / viewport_width
        scale_y = full.height / viewport_height
        crop_box = (
            round(left * scale_x),
            round(top * scale_y),
            round(right * scale_x),
            round(bottom * scale_y),
        )
        full.crop(crop_box).save(CAPTCHA_FILE)

    # 7. 超级鹰识别
    image_bytes = CAPTCHA_FILE.read_bytes()
    result = chaojiying.PostPic(image_bytes, 9103)
    if str(result.get("err_no")) != "0":
        raise RuntimeError(
            f"超级鹰识别失败：{result.get('err_no')} "
            f"{result.get('err_str')}"
        )

    points = []
    for item in str(result.get("pic_str") or "").split("|"):
        item = item.strip()
        if not item:
            continue
        x_str, y_str = item.split(",")
        points.append((float(x_str), float(y_str)))
    if not points:
        raise RuntimeError(f"超级鹰没有返回点击坐标：{result}")

    logger.info("验证码点击顺序：%s", points)

    # 8. 按顺序点击
    await page.bring_to_front()
    for index, (image_x, image_y) in enumerate(points, start=1):
        click_x = left + image_x / scale_x
        click_y = top + image_y / scale_y
        logger.info(
            "第 %s 次点击：图片坐标=(%s, %s)，页面坐标=(%.1f, %.1f)",
            index,
            image_x,
            image_y,
            click_x,
            click_y,
        )
        await page.mouse.click(click_x, click_y)
        await page.wait_for_timeout(500)

    # 9. 等验证码自动校验；如果还停在登录页就再点一次登录
    await page.wait_for_timeout(1500)
    if "passport.vip.com" in page.url:
        try:
            await page.locator("button#J_login_submit").click(timeout=5000)
        except Exception:
            pass


async def login_and_save():
    if not VIP_USERNAME or not VIP_PASSWORD:
        raise SystemExit(
            "缺少登录账号：请通过环境变量 VIP_USERNAME / VIP_PASSWORD 传入"
            "（由 vip_mongo_spider.py 调用时会自动传入）"
        )
    logger.info(
        "启动登录浏览器%s……",
        f"（账号：{VIP_ACCOUNT_ID or VIP_USERNAME}）",
    )
    async with async_playwright() as playwright:
        browser = None
        try:
            browser, context, page = await create_stealth_page(playwright)

            # 缓存验证码图片响应（滑动方案识别时直接复用，避免二次慢请求）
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

            await page.goto(LOGIN_URL, wait_until="load", timeout=60000)
            await fill_login_form(page)
            await page.locator("button#J_login_submit").click()
            logger.info("已提交登录，等待验证码……")

            # 自动识别验证码类型并处理
            captcha_type = await detect_captcha_type(page)
            if captcha_type == "slider":
                await handle_slider_captcha(page, captcha_images)
            elif captcha_type == "click":
                await handle_click_captcha(page, captcha_images)
            elif captcha_type == "none":
                logger.info("未出现验证码（可能免验证登录）")
            else:
                logger.warning("未识别出验证码类型，继续等待登录结果……")

            # 等登录成功：离开 passport.vip.com 说明已经跳回业务页
            await wait_for_login(page)

            # 等登录 cookie 真正写入 context
            cookies = []
            for _ in range(20):
                cookies = await context.cookies()
                if any(
                    cookie.get("name") in AUTH_COOKIE_NAMES
                    for cookie in cookies
                ):
                    break
                await page.wait_for_timeout(500)
            else:
                raise RuntimeError("登录后没有拿到登录 cookie，可能登录未完成")

            # 保存 cookies / storage_state
            try:
                user_agent = await page.evaluate("navigator.userAgent")
            except Exception:
                user_agent = ""
            try:
                user_agent_data = await page.evaluate(
                    """() => {
                        const data = navigator.userAgentData;
                        if (!data) return null;
                        return {
                            brands: data.brands,
                            mobile: data.mobile,
                            platform: data.platform
                        };
                    }"""
                )
            except Exception:
                user_agent_data = None
            try:
                storage_state = await context.storage_state()
            except Exception as exc:
                logger.warning("获取 storage_state 失败：%s", exc)
                storage_state = None

            save_cookies(
                cookies,
                storage_state,
                user_agent,
                user_agent_data,
            )
            logger.info("登录成功，cookies 数量：%s", len(cookies))
        except Exception:
            logger.exception("登录流程失败")
            raise
        finally:
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass


async def test_stealth():
    logger.info("打开 bot.sannysoft.com 检查反检测效果……")
    async with async_playwright() as playwright:
        browser = None
        try:
            browser, context, page = await create_stealth_page(playwright)
            await page.goto(
                "https://bot.sannysoft.com/",
                wait_until="load",
                timeout=60000,
            )
            await page.wait_for_timeout(2000)
            webdriver = await page.evaluate("navigator.webdriver")
            user_agent = await page.evaluate("navigator.userAgent")
            screenshot = SCRIPT_DIR / "stealth_test.png"
            await page.screenshot(path=str(screenshot), full_page=True)
            logger.info("navigator.webdriver = %r", webdriver)
            logger.info("user_agent = %s", user_agent)
            logger.info("截图已保存：%s", screenshot)
        finally:
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass


if __name__ == "__main__":
    if "--test-stealth" in sys.argv:
        asyncio.run(test_stealth())
    else:
        asyncio.run(login_and_save())
