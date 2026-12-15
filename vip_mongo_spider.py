# -*- coding: utf-8 -*-
"""
唯品会：女装/男装/内衣 -> 二级分类 -> 三级标签 -> 品牌 -> 商品
抓取结果写入 MongoDB，可重复运行（自动去重/更新）。

依赖：
    pip install requests pymongo
    自动登录还需要：pip install playwright pillow redis ddddocr opencv-python numpy

登录：
    同目录放置 vip_login.py、vip_login_huadong.py（滑动验证码方案）以及 chaojiying.py。
    vip_login.py 会自动识别验证码类型（滑动 / 点图）并选择对应方案；
    cookies 失效或被风控时，本脚本会自动调用 vip_login.py 重新登录。
    三个账号的登录态按 config/vip_accounts.json 分别保存到各自的 cookie_file。

启动与风控策略（重要）：
    账号登录使用每账号独立的持久化 Chrome profile（data/profiles/<账号>），
    不再每次登录都换一个「新设备」。
    被 TFS（code 11000 / Forbidden by TFS）风控时默认【硬停】：
    不换号重放、不强制重登、不自动打码，账号标记为 tfs_punish 等待人工处理。
    如确需旧的自动恢复行为，设 VIP_TFS_AUTO_RECOVER=1（不建议）。
    全部账号不可用时默认直接停止并提示更换账号/等解封，
    不再逐个强制登录（VIP_FORCE_RELOGIN_ON_ALL_BLOCKED=0）。
    登录结果写入 data/login_results/<账号>.json，按状态区分
    TFS/短信/验证码/密码错误/超时，不再只凭 exit code 1 猜原因。
    账号轮换默认关闭（VIP_ACCOUNT_ROTATE_SECONDS=0）；
    同机多账号同时/快速互切会把账号关联在一起。

断点续爬：
    每抓完一页写入 MongoDB 的 crawl_progress，重新运行默认从断点继续。
    VIP_RESUME=0 关闭续爬；VIP_FORCE_RECRAWL=1 忽略进度全量重抓。

运行：
    python vip_mongo_spider.py

环境变量（可选）：
    MONGO_URI 默认 mongodb://root:123456@127.0.0.1:27017/?authSource=admin
    MONGO_DB  默认 vip_shop
"""

import logging
import json
import math
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pymongo import ASCENDING, MongoClient, UpdateOne
from pymongo.errors import BulkWriteError, PyMongoError

from vip_http import (
    HTTPClient,
    IdentityMissing,
    build_headers as build_http_headers,
    classify_tfs,
    looks_like_risk_http,
    merge_response_cookies,
)
from vip_stealth import account_profile_dir, read_login_result

try:
    import msvcrt
except ImportError:
    msvcrt = None

try:
    import fcntl
except ImportError:
    fcntl = None

BEIJING_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")


def beijing_log_time(timestamp):
    return datetime.fromtimestamp(timestamp, BEIJING_TZ).timetuple()


logging.Formatter.converter = staticmethod(beijing_log_time)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("vip-spider")


# ---------------------------------------------------------------------------
# 登录态：优先从 vip_login.py 生成的 vip_cookies.json 加载；
# 下面的字典只作为兜底（AUTO_LOGIN=False 或首次登录失败时使用）。
# ---------------------------------------------------------------------------
FALLBACK_COOKIES = {}

# 运行时会用文件中的新 cookies 覆盖它
cookies = dict(FALLBACK_COOKIES)

# 默认头只作为兜底；真正发请求时由 vip_http.build_headers() 按「当前账号 +
# 登录浏览器元信息 + 接口域名」生成。这里用 Chrome，不要再用 Edge——
# 登录浏览器是 Chrome，取数却发 Edge UA 是明显的自相矛盾。
BASE_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "zh-CN,zh;q=0.9",
    "origin": "https://list.vip.com",
    "referer": "https://list.vip.com/",
    "sec-ch-ua": '"Chromium";v="158", "Google Chrome";v="158", "Not_A Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-site",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/158.0.0.0 Safari/537.36"
    ),
}
headers = dict(BASE_HEADERS)
BROWSER_META = {}


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
MONGO_URI = os.getenv(
    "MONGO_URI",
    "mongodb://root:123456@127.0.0.1:27017/?authSource=admin",
)
MONGO_DB = os.getenv("MONGO_DB", "vip_shop")

# 登录 / cookies（默认开启自动登录：启动时登录并验证能否真正取到数据；
# 如只想用手动配置的 cookies，可设 VIP_AUTO_LOGIN=0 关闭）
AUTO_LOGIN = os.getenv("VIP_AUTO_LOGIN", "1").strip().lower() not in (
    "0",
    "false",
    "no",
)
# 默认关闭定时轮换：同机同 IP 下 30 分钟换一个号，是最容易被关联的行为之一。
# 如确实要多账号，建议 >= 14400 秒，并且每个账号有独立 profile + 独立出口 IP。
ACCOUNT_ROTATE_SECONDS = int(
    os.getenv("VIP_ACCOUNT_ROTATE_SECONDS", "0")
)
COOKIE_FILE = Path(
    os.getenv(
        "VIP_COOKIE_FILE",
        str(Path(__file__).with_name("data") / "cookies" / "vip_cookies.json"),
    )
).expanduser().resolve()
LOGIN_SCRIPT = Path(
    os.getenv(
        "VIP_LOGIN_SCRIPT",
        str(Path(__file__).with_name("vip_login.py")),
    )
).expanduser().resolve()
LOGIN_TIMEOUT = int(os.getenv("VIP_LOGIN_TIMEOUT", "600"))
LOGIN_COOLDOWN = int(os.getenv("VIP_LOGIN_COOLDOWN", "60"))
ACCOUNTS_FILE = Path(
    os.getenv(
        "VIP_ACCOUNTS_FILE",
        str(Path(__file__).with_name("config") / "vip_accounts.json"),
    )
).expanduser().resolve()
ACCOUNT_STATE_FILE = Path(
    os.getenv(
        "VIP_ACCOUNT_STATE_FILE",
        str(Path(__file__).with_name("config") / "vip_account_state.json"),
    )
).expanduser().resolve()
LOGIN_FAILURE_WINDOW = int(os.getenv("VIP_LOGIN_FAILURE_WINDOW", "3"))
LOGIN_FAILURE_LIMIT = int(os.getenv("VIP_LOGIN_FAILURE_LIMIT", "2"))
LOGIN_FAILURE_BLOCK_SECONDS = int(
    os.getenv("VIP_LOGIN_FAILURE_BLOCK_SECONDS", "600")
)
RISK_BLOCK_SECONDS = int(os.getenv("VIP_RISK_BLOCK_SECONDS", "1800"))
# 重新登录拿到新 cookies 后仍然被 TFS 风控：账号冷却 1 小时（旧策略，仅兼容）
TFS_RELOGIN_BLOCK_SECONDS = int(
    os.getenv("VIP_TFS_RELOGIN_BLOCK_SECONDS", "3600")
)

# --- 风控策略（默认：TFS 硬停，不再自动重登/跨号重放） ---
TFS_PUNISH_BLOCK_SECONDS = int(
    os.getenv("VIP_TFS_PUNISH_BLOCK_SECONDS", "86400")
)
AUTO_UNBLOCK_TFS = os.getenv("VIP_AUTO_UNBLOCK_TFS", "0").strip().lower() in (
    "1",
    "true",
    "yes",
)
TFS_AUTO_RECOVER = os.getenv("VIP_TFS_AUTO_RECOVER", "0").strip().lower() in (
    "1",
    "true",
    "yes",
)
FORCE_RELOGIN_ON_ALL_BLOCKED = os.getenv(
    "VIP_FORCE_RELOGIN_ON_ALL_BLOCKED", "0"
).strip().lower() in ("1", "true", "yes")
LOGIN_DAILY_LIMIT = max(1, int(os.getenv("VIP_LOGIN_DAILY_LIMIT", "1")))
LOGIN_GLOBAL_GAP_SECONDS = int(
    os.getenv("VIP_LOGIN_GLOBAL_GAP_SECONDS", "1800")
)
POST_LOGIN_GRACE_SECONDS = int(
    os.getenv("VIP_POST_LOGIN_GRACE_SECONDS", "45")
)

# --- 请求层 ---
HTTP_BACKEND = os.getenv("VIP_HTTP_BACKEND", "curl_cffi").strip().lower()
IMPERSONATE = os.getenv("VIP_IMPERSONATE", "chrome").strip() or "chrome"
PROXY_MODE = os.getenv("VIP_PROXY_MODE", "account").strip().lower()
LOGIN_MODE = os.getenv("VIP_LOGIN_MODE", "auto").strip().lower()
MANUAL_LOGIN_FALLBACK = os.getenv("VIP_MANUAL_FALLBACK", "0").strip().lower() in (
    "1",
    "true",
    "yes",
)
FORCE_REFRESH_COOLDOWN = int(
    os.getenv("VIP_FORCE_REFRESH_COOLDOWN", "600")
)
TFS_SWITCH_THRESHOLD = int(
    os.getenv("VIP_TFS_SWITCH_THRESHOLD", "2")
)
ACCOUNT_STICKY_SECONDS = int(
    os.getenv("VIP_ACCOUNT_STICKY_SECONDS", "120")
)
ACCOUNT_RECHECK_WAIT = int(os.getenv("VIP_ACCOUNT_RECHECK_WAIT", "300"))
ACCOUNT_RECHECK_ROUNDS = int(os.getenv("VIP_ACCOUNT_RECHECK_ROUNDS", "8"))
# 全部账号冷却时，最多等待这么久再放弃（默认 70 分钟，能覆盖 1 小时冷却）
ACCOUNT_MAX_WAIT_SECONDS = int(
    os.getenv("VIP_ACCOUNT_MAX_WAIT_SECONDS", "4200")
)
MIN_REQUEST_INTERVAL = float(os.getenv("VIP_MIN_REQUEST_INTERVAL", "5.0"))
MAX_REQUEST_INTERVAL = float(os.getenv("VIP_MAX_REQUEST_INTERVAL", "15.0"))
LONG_PAUSE_PROB = float(os.getenv("VIP_LONG_PAUSE_PROB", "0.08"))
LONG_PAUSE_MIN = float(os.getenv("VIP_LONG_PAUSE_MIN", "25"))
LONG_PAUSE_MAX = float(os.getenv("VIP_LONG_PAUSE_MAX", "75"))
# 页内/页间/品牌间的固定停顿（与 pace_request 的请求间隔分开）
CHUNK_SLEEP_MIN = float(os.getenv("VIP_CHUNK_SLEEP_MIN", "1.0"))
CHUNK_SLEEP_MAX = float(os.getenv("VIP_CHUNK_SLEEP_MAX", "2.0"))
PAGE_SLEEP_MIN = float(os.getenv("VIP_PAGE_SLEEP_MIN", "0.8"))
PAGE_SLEEP_MAX = float(os.getenv("VIP_PAGE_SLEEP_MAX", "1.5"))
BRAND_SLEEP_MIN = float(os.getenv("VIP_BRAND_SLEEP_MIN", "0.5"))
BRAND_SLEEP_MAX = float(os.getenv("VIP_BRAND_SLEEP_MAX", "1.0"))
RESUME_CRAWL = os.getenv("VIP_RESUME", "1").strip().lower() not in (
    "0",
    "false",
    "no",
)
FORCE_RECRAWL = os.getenv("VIP_FORCE_RECRAWL", "0").strip().lower() in (
    "1",
    "true",
    "yes",
)
SEED_PROGRESS_FROM_DB = os.getenv("VIP_SEED_FROM_DB", "1").strip().lower() not in (
    "0",
    "false",
    "no",
)
# 强登录态：VipRUID 之类的长期 cookie 不能单独作为「登录有效」依据。
AUTH_COOKIE_NAMES = {
    "PASSPORT_ACCESS_TOKEN",
    "VipLID",
}

ACCOUNTS = []
ACCOUNT_STATE = {}
ACTIVE_ACCOUNT = None
ACTIVE_ACCOUNT_SINCE = 0.0
NEXT_ROTATE_CHECK_AT = 0.0
LOGIN_ATTEMPTS = {}
LAST_REQUEST_AT = 0.0
LAST_FORCE_REFRESH_AT = 0.0
TFS_FAILED_ACCOUNTS = set()
TFS_FAILED_ORDER = []
TFS_STREAK = {}
LAST_SUCCESS_AT = {}
SINGLE_INSTANCE_LOCK = None
HTTP_CLIENT = None
LOGIN_RESULTS = {}
LOGIN_DEFERRED = set()
PERSIST_COOKIE_COUNTER = 0
COOKIE_DIRTY = False
LAST_LOGIN_ATTEMPT_AT = 0.0

CATEGORY_HIERARCHY_ID = "117"
CATEGORY_ROOT_ID = "30074"

PAGE_SIZE = 120
ID_BATCH_SIZE = 50

# 调试用：0 表示不限制
MAX_CATEGORIES = 0
MAX_BRANDS_PER_CATEGORY = 0

# 商品很多时建议保持 False，只输出分页进度
VERBOSE_PRODUCTS = False

RANK_URL = "https://mapi-pc.vip.com/vips-mobile/rest/shopping/pc/product/list/rank/rule/v2"
MODULE_URL = "https://mapi-pc.vip.com/vips-mobile/rest/shopping/pc/product/module/list/v2"
FILTER_URL = "https://mapi-pc.vip.com/vips-mobile/rest/shopping/pc/rule/product/filters/v1"
CATEGORY_TAB_URL = "https://mapi-pc.vip.com/vips-mobile/rest/shopping/pc/category/index/get_tab_data/v1"


# ---------------------------------------------------------------------------
# MongoDB
# ---------------------------------------------------------------------------
client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
db = client[MONGO_DB]

categories_col = db["categories"]
brands_col = db["brands"]
products_col = db["products"]
scrape_runs_col = db["scrape_runs"]
crawl_progress_col = db["crawl_progress"]

STATS = {
    "categories": 0,
    "brands": 0,
    "products": 0,
    "pages": 0,
    "relogins": 0,
    "account_switches": 0,
    "scheduled_rotations": 0,
    "login_failures": 0,
    "skipped_brands": 0,
    "resumed_brands": 0,
    "errors": 0,
}


def beijing_now():
    # BSON Date 本身不保存时区；这里按北京时间墙上时间写入，便于直接查看。
    return datetime.now(BEIJING_TZ).replace(tzinfo=None)


def pace_request():
    """对数正态节奏 + 小概率长停顿，避免「均匀 2-4 秒」的机器节奏。"""
    global LAST_REQUEST_AT
    if MAX_REQUEST_INTERVAL <= 0:
        return

    minimum = max(0.1, MIN_REQUEST_INTERVAL)
    maximum = max(minimum, MAX_REQUEST_INTERVAL)
    # 中位数 ≈ MIN_REQUEST_INTERVAL，尾部自然拉长
    target_interval = random.lognormvariate(math.log(minimum), 0.55)
    target_interval = min(max(target_interval, minimum), maximum)
    if random.random() < max(0.0, min(1.0, LONG_PAUSE_PROB)):
        target_interval += random.uniform(LONG_PAUSE_MIN, LONG_PAUSE_MAX)
        logger.info("请求间隔加入长停顿，本次等待 %.0f 秒", target_interval)

    elapsed = time.time() - LAST_REQUEST_AT
    wait_seconds = target_interval - elapsed
    if wait_seconds > 0:
        time.sleep(wait_seconds)
    LAST_REQUEST_AT = time.time()


class AuthExpired(RuntimeError):
    """账号池里没有可继续使用的登录态。"""


class AuthFailure(RuntimeError):
    """单次请求遇到登录失效或风控，交给上层换号/重登。"""

    def __init__(self, reason, is_tfs=False):
        super().__init__(reason)
        self.reason = reason
        self.is_tfs = is_tfs


COOKIE_STATE = {
    "loaded_at": None,
    "source": None,
    "last_login_attempt": 0.0,
}


def read_cookie_payload():
    if not COOKIE_FILE.exists():
        return None
    try:
        payload = json.loads(COOKIE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("读取 cookies 文件失败：%s（%s）", COOKIE_FILE, exc)
        return None

    if isinstance(payload, list):
        return {"saved_at": None, "cookies": payload}
    if isinstance(payload, dict) and isinstance(payload.get("cookies"), list):
        return payload

    logger.warning("cookies 文件格式不正确：%s", COOKIE_FILE)
    return None


def build_request_cookies(raw_cookies):
    now = time.time()
    items = []
    for item in raw_cookies:
        if not isinstance(item, dict):
            continue

        domain = str(item.get("domain") or "").lower()
        if domain and not (
            domain == "vip.com" or domain.endswith(".vip.com")
        ):
            continue

        name = item.get("name")
        value = item.get("value")
        if not name or value is None:
            continue

        try:
            expires = float(item.get("expires"))
        except (TypeError, ValueError):
            expires = -1
        if expires > 0 and expires <= now:
            continue

        # 更具体的域名放在后面，同名 cookie 优先使用具体域名的值
        items.append((len(domain), str(name), str(value)))

    items.sort(key=lambda item: item[0])
    return {name: value for _, name, value in items}


def has_auth_cookie(cookie_dict):
    return bool(AUTH_COOKIE_NAMES.intersection(cookie_dict))


def reset_headers():
    headers.clear()
    headers.update(BASE_HEADERS)


def apply_browser_metadata(payload):
    """记录登录浏览器的 UA / Client Hints / 窗口尺寸，供请求层按账号使用。

    关键点：每次都先 reset，绝不继承上一账号的 UA/Client Hints。
    """
    global BROWSER_META

    reset_headers()
    user_agent = payload.get("user_agent")
    user_agent_data = payload.get("user_agent_data")
    browser_meta = payload.get("browser_meta")

    meta = {}
    if isinstance(browser_meta, dict):
        meta.update(browser_meta)
    if user_agent and not meta.get("ua"):
        meta["ua"] = str(user_agent)
    if isinstance(user_agent_data, dict) and not meta.get("ua_data"):
        meta["ua_data"] = user_agent_data
    BROWSER_META = meta

    account = get_active_account()
    if account is not None:
        account["browser_meta"] = dict(meta)

    if not meta.get("ua"):
        logger.warning(
            "cookies 中缺少浏览器 UA/browser_meta，请求将使用默认 Chrome 头；"
            "建议用新版 vip_login.py 重新登录生成"
        )
        return

    headers["user-agent"] = str(meta["ua"])
    ua_data = meta.get("ua_data")
    if isinstance(ua_data, dict):
        brands = ua_data.get("brands")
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
                headers["sec-ch-ua"] = ", ".join(parts)

        platform = ua_data.get("platform")
        if platform:
            headers["sec-ch-ua-platform"] = f'"{platform}"'

        mobile = ua_data.get("mobile")
        if mobile is not None:
            headers["sec-ch-ua-mobile"] = "?1" if mobile else "?0"

    languages = meta.get("languages")
    if isinstance(languages, list) and languages:
        headers["accept-language"] = ",".join(str(item) for item in languages)

    logger.info("已同步登录浏览器的 User-Agent / Client Hints / 窗口尺寸")


def current_viewport():
    """返回与登录浏览器一致的屏幕尺寸（字符串，供接口参数使用）。

    旧代码硬编码的 1707x960 与真实 screen 尺寸一致，说明页面取的是屏幕尺寸；
    这里优先用 screen，缺失时再退回 inner。
    """
    meta = BROWSER_META or {}
    width = meta.get("screen_width") or meta.get("inner_width") or 1707
    height = meta.get("screen_height") or meta.get("inner_height") or 960
    try:
        return str(int(width)), str(int(height))
    except (TypeError, ValueError):
        return "1707", "960"


def refresh_http_client():
    """账号切换后重建 HTTP 会话（curl_cffi/requests + 代理）。"""
    global HTTP_CLIENT
    if HTTP_CLIENT is not None:
        try:
            HTTP_CLIENT.close()
        except Exception:
            pass
        HTTP_CLIENT = None
    account = get_active_account()
    if account is None:
        return None
    HTTP_CLIENT = HTTPClient(
        account,
        backend=HTTP_BACKEND,
        impersonate=IMPERSONATE,
    )
    return HTTP_CLIENT


def load_cookies_from_file(min_saved_at=None):
    global cookies
    payload = read_cookie_payload()
    if not payload:
        return False

    if min_saved_at is not None:
        try:
            saved_at = float(payload.get("saved_at"))
        except (TypeError, ValueError):
            saved_at = None
        if saved_at is None or saved_at < min_saved_at:
            logger.error("cookies 文件不是本次登录新生成的，拒绝使用")
            return False

    new_cookies = build_request_cookies(payload.get("cookies") or [])
    if not new_cookies:
        logger.warning("cookies 文件为空或全部过期：%s", COOKIE_FILE)
        return False
    if not has_auth_cookie(new_cookies):
        logger.warning("cookies 中没有登录态字段，可能没有登录成功：%s", COOKIE_FILE)
        return False

    cookies.clear()
    cookies.update(new_cookies)
    reset_headers()
    apply_browser_metadata(payload)
    refresh_http_client()
    COOKIE_STATE["loaded_at"] = time.time()
    COOKIE_STATE["source"] = str(COOKIE_FILE)
    logger.info("已加载 cookies：%s 个（%s）", len(new_cookies), COOKIE_FILE)
    return True


def write_json_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def read_json_file(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("读取 %s 失败：%s", path, exc)
        return default


def account_cookie_path(account):
    raw_path = account.get("cookie_file") or f"vip_cookies_{account['id']}.json"
    path = Path(raw_path)
    if not path.is_absolute():
        path = Path(__file__).resolve().parent / path
    return path.expanduser().resolve()


def load_accounts():
    global ACCOUNTS
    data = read_json_file(ACCOUNTS_FILE, None)
    accounts_data = data.get("accounts") if isinstance(data, dict) else data
    if not isinstance(accounts_data, list):
        raise RuntimeError(f"账号池配置格式错误：{ACCOUNTS_FILE}")

    accounts = []
    for index, item in enumerate(accounts_data, 1):
        if not isinstance(item, dict):
            continue
        account_id = str(item.get("id") or f"acc{index}").strip()
        username = str(item.get("username") or "").strip()
        password = str(item.get("password") or "")
        if not account_id or not username or not password:
            continue
        accounts.append(
            {
                "id": account_id,
                "username": username,
                "password": password,
                "cookie_file": item.get("cookie_file")
                or f"vip_cookies_{account_id}.json",
                "profile_dir": item.get("profile_dir"),
                "proxy": item.get("proxy"),
                "locale": item.get("locale") or "zh-CN",
                "timezone": item.get("timezone") or "Asia/Shanghai",
                "accept_language": item.get("accept_language")
                or "zh-CN,zh;q=0.9",
                "enabled": bool(item.get("enabled", True)),
            }
        )

    if not accounts:
        raise RuntimeError(f"账号池没有有效账号：{ACCOUNTS_FILE}")
    ACCOUNTS = accounts
    return accounts


def save_account_state():
    write_json_atomic(ACCOUNT_STATE_FILE, ACCOUNT_STATE)


def load_account_state():
    global ACCOUNT_STATE
    data = read_json_file(ACCOUNT_STATE_FILE, {})
    if not isinstance(data, dict):
        data = {}

    raw_accounts = data.get("accounts")
    if not isinstance(raw_accounts, dict):
        raw_accounts = {}

    state_accounts = {}
    for account in ACCOUNTS:
        entry = raw_accounts.get(account["id"])
        if not isinstance(entry, dict):
            entry = {}
        history = entry.get("login_history")
        if not isinstance(history, list):
            history = []
        raw_attempts = entry.get("login_attempts")
        state_accounts[account["id"]] = {
            "login_history": history[-10:],
            "blocked_until": float(entry.get("blocked_until") or 0),
            "block_kind": entry.get("block_kind"),
            "block_reason": entry.get("block_reason"),
            "last_error": entry.get("last_error"),
            "last_login_result": entry.get("last_login_result"),
            "login_attempts": raw_attempts if isinstance(raw_attempts, dict) else {},
            "last_login_at": float(entry.get("last_login_at") or 0),
        }

    active = str(data.get("active_account") or "")
    enabled_ids = [a["id"] for a in ACCOUNTS if a.get("enabled", True)]
    if active not in enabled_ids:
        active = enabled_ids[0] if enabled_ids else ACCOUNTS[0]["id"]

    raw_risk_list = data.get("risk_list")
    risk_list = []
    if isinstance(raw_risk_list, list):
        risk_list = [
            str(account_id)
            for account_id in raw_risk_list
            if str(account_id) in state_accounts
        ]

    ACCOUNT_STATE = {
        "active_account": active,
        "last_rotated_at": float(data.get("last_rotated_at") or 0),
        "last_login_attempt_at": float(data.get("last_login_attempt_at") or 0),
        "risk_list": risk_list,
        "accounts": state_accounts,
    }
    save_account_state()
    return ACCOUNT_STATE


def get_account(account_id):
    for account in ACCOUNTS:
        if account["id"] == account_id:
            return account
    return None


def get_account_state(account_id):
    return ACCOUNT_STATE["accounts"].setdefault(
        account_id,
        {
            "login_history": [],
            "blocked_until": 0,
            "block_kind": None,
            "block_reason": None,
            "last_error": None,
            "last_login_result": None,
            "login_attempts": {},
            "last_login_at": 0,
        },
    )


def is_account_available(account):
    if not account or not account.get("enabled", True):
        return False
    entry = get_account_state(account["id"])
    kind = entry.get("block_kind")
    blocked_until = float(entry.get("blocked_until") or 0)
    # TFS punish / 人工处理：只有人工清除或显式开启自动解封才恢复
    if kind in ("tfs_punish", "manual") and not AUTO_UNBLOCK_TFS:
        return False
    return blocked_until <= time.time()


def get_active_account():
    account = get_account(ACCOUNT_STATE.get("active_account"))
    if account and account.get("enabled", True):
        return account
    return next((a for a in ACCOUNTS if a.get("enabled", True)), None)


def set_active_account(account_id, persist=True):
    global COOKIE_FILE, ACTIVE_ACCOUNT, ACTIVE_ACCOUNT_SINCE, NEXT_ROTATE_CHECK_AT
    account = get_account(account_id)
    if not account:
        return False
    account_changed = (
        ACTIVE_ACCOUNT is None or ACTIVE_ACCOUNT["id"] != account_id
    )
    ACTIVE_ACCOUNT = account
    COOKIE_FILE = account_cookie_path(account)
    ACCOUNT_STATE["active_account"] = account_id
    if account_changed:
        now = time.time()
        ACTIVE_ACCOUNT_SINCE = now
        NEXT_ROTATE_CHECK_AT = 0.0
        ACCOUNT_STATE["last_rotated_at"] = now
        reset_headers()
        refresh_http_client()
    if persist:
        save_account_state()
    if account_changed or persist:
        logger.info("当前账号：%s（%s）", account_id, account["username"])
    return True


def ordered_enabled_accounts(after_id=None):
    enabled = [item for item in ACCOUNTS if item.get("enabled", True)]
    if not enabled or not after_id:
        return enabled
    for index, item in enumerate(enabled):
        if item["id"] == after_id:
            return enabled[index + 1 :] + enabled[: index + 1]
    return enabled


def next_available_account(exclude_id=None):
    ref_id = exclude_id or (
        ACTIVE_ACCOUNT["id"]
        if ACTIVE_ACCOUNT
        else ACCOUNT_STATE.get("active_account")
    )
    for account in ordered_enabled_accounts(after_id=ref_id):
        if exclude_id and account["id"] == exclude_id:
            continue
        if is_account_available(account):
            return account
    return None


def first_available_account(exclude_id=None):
    return next_available_account(exclude_id=exclude_id)


def maybe_rotate_account():
    global NEXT_ROTATE_CHECK_AT
    if ACCOUNT_ROTATE_SECONDS <= 0 or not ACTIVE_ACCOUNT:
        return False

    now = time.time()
    elapsed = now - ACTIVE_ACCOUNT_SINCE
    if elapsed < ACCOUNT_ROTATE_SECONDS:
        return False
    if NEXT_ROTATE_CHECK_AT and now < NEXT_ROTATE_CHECK_AT:
        return False

    clear_expired_account_blocks()
    current = ACTIVE_ACCOUNT
    candidate = next_available_account(exclude_id=current["id"])
    if not candidate or not account_has_valid_cookies(candidate):
        NEXT_ROTATE_CHECK_AT = now + 60.0
        logger.info(
            "账号 %s 已连续使用 %.1f 分钟，已达轮换时间，但暂无其他可用账号，60 秒后再检查",
            current["id"],
            elapsed / 60.0,
        )
        return False

    previous_id = current["id"]
    logger.info(
        "定时轮换（已使用 %.1f 分钟）：%s（%s） -> %s（%s）",
        elapsed / 60.0,
        previous_id,
        current["username"],
        candidate["id"],
        candidate["username"],
    )
    set_active_account(candidate["id"])
    if not load_cookies_from_file():
        logger.warning(
            "定时轮换加载账号 %s cookies 失败，切回原账号 %s",
            candidate["id"],
            previous_id,
        )
        set_active_account(previous_id)
        load_cookies_from_file()
        NEXT_ROTATE_CHECK_AT = now + 60.0
        return False

    STATS["account_switches"] += 1
    STATS["scheduled_rotations"] += 1
    return True


def clear_expired_account_blocks():
    """只自动清理普通冷却；TFS punish / 人工处理必须显式清除。"""
    now = time.time()
    risk_list = ACCOUNT_STATE.setdefault("risk_list", [])
    changed = False
    for account in ACCOUNTS:
        entry = get_account_state(account["id"])
        blocked_until = float(entry.get("blocked_until") or 0)
        if not blocked_until or blocked_until > now:
            continue
        kind = entry.get("block_kind")
        if kind in ("tfs_punish", "manual") and not AUTO_UNBLOCK_TFS:
            # 时间到了也不解除：TFS 惩罚不等于普通冷却
            continue
        entry["blocked_until"] = 0
        entry["block_kind"] = None
        entry["block_reason"] = None
        entry["last_error"] = None
        if account["id"] in risk_list:
            risk_list.remove(account["id"])
        changed = True
    if changed:
        save_account_state()
    return changed


def all_accounts_risk_blocked():
    enabled = [item for item in ACCOUNTS if item.get("enabled", True)]
    if not enabled:
        return False
    for account in enabled:
        entry = get_account_state(account["id"])
        if entry.get("block_kind") not in ("tfs_punish", "manual"):
            return False
    return True


def enabled_accounts_from_active():
    """按配置顺序返回启用账号，从当前活跃账号开始排。"""
    enabled = [item for item in ACCOUNTS if item.get("enabled", True)]
    start_id = ACCOUNT_STATE.get("active_account")
    ids = [item["id"] for item in enabled]
    if start_id in ids:
        index = ids.index(start_id)
        return enabled[index:] + enabled[:index]
    return enabled


def wait_for_available_account(reason):
    """等待任意账号冷却结束（最长 ACCOUNT_MAX_WAIT_SECONDS）。"""
    if all_accounts_risk_blocked():
        logger.error(
            "全部账号处于 TFS 风控/人工处理状态，等待没有意义；"
            "请更换账号/环境，或人工处理后运行 scripts/clear_account_risk.py"
        )
        return None
    waited = 0.0
    while waited < ACCOUNT_MAX_WAIT_SECONDS:
        clear_expired_account_blocks()
        account = first_available_account()
        if account:
            logger.info(
                "重新检测到可用账号：%s（%s）",
                account["id"],
                account["username"],
            )
            return account

        now = time.time()
        wait_times = [
            float(get_account_state(item["id"]).get("blocked_until") or 0) - now
            for item in ACCOUNTS
            if item.get("enabled", True)
            and float(get_account_state(item["id"]).get("blocked_until") or 0) > now
        ]
        next_unblock = min(wait_times) if wait_times else ACCOUNT_RECHECK_WAIT
        wait_seconds = max(5.0, min(next_unblock, ACCOUNT_RECHECK_WAIT))
        logger.warning(
            "所有账号暂不可用（%s），最近 %.0f 秒后解封，等待 %.0f 秒后重新检测（已等待 %.0f 秒）",
            reason,
            max(0.0, next_unblock),
            wait_seconds,
            waited,
        )
        time.sleep(wait_seconds)
        waited += wait_seconds

    clear_expired_account_blocks()
    return first_available_account()


def relogin_all_unavailable(reason):
    """所有账号都不可用时：默认不做任何强制重登（风控期重登会加深关联）。

    旧行为（逐个强制登录）仅在 VIP_FORCE_RELOGIN_ON_ALL_BLOCKED=1 时保留。
    """
    if not FORCE_RELOGIN_ON_ALL_BLOCKED:
        logger.error(
            "所有账号都不可用（%s）；默认停止自动恢复。风控期强制重登/换号"
            "会被 TFS 视为同一批账号在硬闯。请更换账号或换 IP/设备；"
            "如只是普通冷却，等待即可。",
            reason,
        )
        return None

    for account in enabled_accounts_from_active():
        account_id = account["id"]
        set_active_account(account_id)
        logger.warning(
            "账号 %s（%s）不可用（%s），尝试重新登录刷新 cookies……",
            account_id,
            account["username"],
            reason,
        )

        if not AUTO_LOGIN:
            logger.warning(
                "账号 %s 需要重新登录，但 AUTO_LOGIN=False，跳过", account_id
            )
            continue

        if not login_account(account, f"{reason}，强制重新登录", force=True):
            logger.warning(
                "账号 %s 重新登录失败，冷却 %s 秒",
                account_id,
                LOGIN_FAILURE_BLOCK_SECONDS,
            )
            block_account(
                account_id,
                LOGIN_FAILURE_BLOCK_SECONDS,
                "全部不可用后重新登录失败",
            )
            continue

        status = verify_data_access()
        if status == "ok":
            unblock_account(account_id)
            LAST_SUCCESS_AT[account_id] = time.time()
            logger.info("账号 %s 重新登录后取数正常，恢复使用", account_id)
            return account

        if status == "tfs":
            logger.warning(
                "账号 %s 重新登录后仍被 TFS 风控，冷却 %s 秒（1 小时）",
                account_id,
                TFS_RELOGIN_BLOCK_SECONDS,
            )
            block_account(
                account_id,
                TFS_RELOGIN_BLOCK_SECONDS,
                "重新登录后仍被 TFS 风控，冷却 1 小时",
            )
        else:
            logger.warning(
                "账号 %s 重新登录后取数验证失败（%s），冷却 %s 秒",
                account_id,
                status,
                LOGIN_FAILURE_BLOCK_SECONDS,
            )
            block_account(
                account_id,
                LOGIN_FAILURE_BLOCK_SECONDS,
                f"重新登录后取数验证失败：{status}",
            )

    return None


def account_has_valid_cookies(account):
    path = account_cookie_path(account)
    if not path.exists():
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if isinstance(payload, list):
        payload = {"cookies": payload}
    if not isinstance(payload, dict):
        return False
    request_cookies = build_request_cookies(payload.get("cookies") or [])
    return has_auth_cookie(request_cookies)


def record_login_result(
    account_id,
    success,
    error=None,
    status=None,
    exit_code=None,
):
    entry = get_account_state(account_id)
    history = entry.setdefault("login_history", [])
    history.append(
        {
            "success": bool(success),
            "at": time.time(),
            "error": error,
            "status": status,
        }
    )
    entry["login_history"] = history[-10:]
    entry["last_error"] = None if success else error
    entry["last_login_at"] = time.time()
    if status is not None:
        entry["last_login_result"] = {
            "status": status,
            "exit_code": exit_code,
            "at": time.time(),
        }
    if success:
        # 登录成功也不能自动解除 TFS punish：登录成功 ≠ TFS 信任
        if (
            entry.get("block_kind") in ("tfs_punish", "manual")
            and not AUTO_UNBLOCK_TFS
        ):
            pass
        else:
            entry["blocked_until"] = 0
            entry["block_kind"] = None
            entry["block_reason"] = None
            risk_list = ACCOUNT_STATE.setdefault("risk_list", [])
            if account_id in risk_list:
                risk_list.remove(account_id)
    save_account_state()


def login_attempts_today(account_id):
    entry = get_account_state(account_id)
    attempts = entry.setdefault("login_attempts", {})
    today = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")
    return int(attempts.get(today, 0))


def record_login_attempt(account_id):
    global LAST_LOGIN_ATTEMPT_AT
    entry = get_account_state(account_id)
    attempts = entry.setdefault("login_attempts", {})
    today = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")
    attempts[today] = int(attempts.get(today, 0)) + 1
    # 只保留最近 14 天
    for key in list(attempts):
        if key < today and len(attempts) > 14:
            attempts.pop(key, None)
    LAST_LOGIN_ATTEMPT_AT = time.time()
    ACCOUNT_STATE["last_login_attempt_at"] = LAST_LOGIN_ATTEMPT_AT
    save_account_state()


def global_login_gap_ok():
    last = float(ACCOUNT_STATE.get("last_login_attempt_at") or 0)
    return (time.time() - last) >= LOGIN_GLOBAL_GAP_SECONDS


def recent_login_failures(account_id):
    history = get_account_state(account_id).get("login_history") or []
    recent = history[-LOGIN_FAILURE_WINDOW:]
    return sum(1 for item in recent if not item.get("success"))


def should_switch_account(account_id):
    return recent_login_failures(account_id) >= LOGIN_FAILURE_LIMIT


BLOCK_PRECEDENCE = {
    "tfs_punish": 5,
    "manual": 4,
    "credentials": 3,
    "login_failure": 2,
    "network": 1,
    "rate_limit": 1,
}


def block_account(account_id, seconds, reason, kind="login_failure"):
    """标记账号不可用；强类型（TFS/人工）不会被弱类型覆盖或缩短。"""
    entry = get_account_state(account_id)
    now = time.time()
    new_until = now + max(0, seconds)
    existing_kind = entry.get("block_kind")
    if (
        existing_kind
        and BLOCK_PRECEDENCE.get(existing_kind, 0)
        > BLOCK_PRECEDENCE.get(kind, 0)
    ):
        entry["blocked_until"] = max(
            float(entry.get("blocked_until") or 0),
            new_until,
        )
        entry["last_error"] = reason
        if not entry.get("block_reason"):
            entry["block_reason"] = reason
    else:
        entry["blocked_until"] = new_until
        entry["block_kind"] = kind
        entry["block_reason"] = reason
        entry["last_error"] = reason
    risk_list = ACCOUNT_STATE.setdefault("risk_list", [])
    if account_id not in risk_list:
        risk_list.append(account_id)
    save_account_state()


def unblock_account(account_id, force=False):
    entry = get_account_state(account_id)
    if (
        entry.get("block_kind") in ("tfs_punish", "manual")
        and not force
        and not AUTO_UNBLOCK_TFS
    ):
        logger.warning(
            "账号 %s 处于 %s 状态，拒绝自动解除；如确认已人工处理，"
            "运行 scripts/clear_account_risk.py --account %s",
            account_id,
            entry.get("block_kind"),
            account_id,
        )
        return False
    entry["blocked_until"] = 0
    entry["block_kind"] = None
    entry["block_reason"] = None
    entry["last_error"] = None
    risk_list = ACCOUNT_STATE.setdefault("risk_list", [])
    if account_id in risk_list:
        risk_list.remove(account_id)
    save_account_state()
    return True


def switch_to_next_account(exclude_id, reason):
    account = first_available_account(exclude_id)
    if not account:
        logger.error("没有其他可用账号（%s）", reason)
        return None
    STATS["account_switches"] += 1
    logger.warning(
        "账号切换：%s -> %s（%s）",
        exclude_id,
        account["id"],
        reason,
    )
    set_active_account(account["id"])
    return account


def init_accounts():
    load_accounts()
    load_account_state()
    clear_expired_account_blocks()
    account = get_active_account()
    if not account:
        raise RuntimeError("账号池没有可用账号")

    if not is_account_available(account):
        replacement = first_available_account(exclude_id=account["id"])
        if not replacement:
            if all_accounts_risk_blocked():
                raise RuntimeError(
                    "全部账号处于 TFS 风控/人工处理状态；默认不自动重登。"
                    "请更换账号或等解封后运行 scripts/clear_account_risk.py"
                )
            logger.warning(
                "启动时全部账号暂不可用，等待冷却恢复（不强制重登）……"
            )
            replacement = wait_for_available_account(
                "启动时全部账号不可用"
            )
        if not replacement:
            raise RuntimeError("账号池没有可用账号，等待后仍没有恢复")
        account = replacement

    set_active_account(account["id"])
    enabled_accounts = [item for item in ACCOUNTS if item.get("enabled", True)]
    rotate_desc = (
        f"每 {ACCOUNT_ROTATE_SECONDS} 秒定时轮换"
        if ACCOUNT_ROTATE_SECONDS > 0
        else "未开启定时轮换"
    )
    logger.info(
        "账号池就绪（启用 %s 个，%s）：%s",
        len(enabled_accounts),
        rotate_desc,
        ", ".join(
            f"{item['id']}:{item['username']}" for item in enabled_accounts
        ),
    )


LOGIN_STATUS_BLOCKS = {
    "tfs_punish": (TFS_PUNISH_BLOCK_SECONDS, "tfs_punish", "TFS 风控 punish"),
    "tfs_captcha": (TFS_PUNISH_BLOCK_SECONDS, "tfs_punish", "TFS 验证码风控"),
    "tfs_verify": (TFS_PUNISH_BLOCK_SECONDS, "tfs_punish", "TFS 身份核验"),
    "sms_required": (7 * 86400, "manual", "需要短信/人工身份核验"),
    "needs_manual": (86400, "manual", "需要人工登录"),
    "bad_credentials": (7 * 86400, "credentials", "账号或密码错误"),
    "captcha_failed": (6 * 3600, "login_failure", "验证码识别失败"),
    "timeout": (1800, "network", "登录超时"),
    "network_error": (1800, "network", "登录网络错误"),
    "profile_locked": (300, "network", "profile 被占用"),
    "config_error": (0, "login_failure", "登录配置错误"),
    "failure": (1800, "login_failure", "登录失败"),
}


def _login_env(account):
    env = os.environ.copy()
    account_id = account["id"]
    env["VIP_USERNAME"] = account["username"]
    env["VIP_PASSWORD"] = account["password"]
    env["VIP_ACCOUNT_ID"] = account_id
    env["VIP_COOKIE_FILE"] = str(COOKIE_FILE)
    env["VIP_STORAGE_FILE"] = str(
        COOKIE_FILE.with_name(f"vip_storage_state_{account_id}.json")
    )
    env["VIP_PROFILE_DIR"] = str(account_profile_dir(account))
    proxy = account.get("proxy")
    env["VIP_ACCOUNT_PROXY"] = (
        json.dumps(proxy, ensure_ascii=False) if proxy else ""
    )
    env["VIP_LOGIN_MODE"] = LOGIN_MODE
    env["VIP_MANUAL_FALLBACK"] = "1" if MANUAL_LOGIN_FALLBACK else "0"
    env["VIP_CAPTCHA_MAX_ATTEMPTS"] = os.getenv(
        "VIP_CAPTCHA_MAX_ATTEMPTS", "1"
    )
    env["VIP_WARMUP"] = os.getenv("VIP_WARMUP", "1")
    env["VIP_DEBUG_CAPTCHA"] = os.getenv("VIP_DEBUG_CAPTCHA", "0")
    env["VIP_LOCALE"] = account.get("locale") or "zh-CN"
    env["VIP_TIMEZONE"] = account.get("timezone") or "Asia/Shanghai"
    env["VIP_ACCEPT_LANGUAGE"] = (
        account.get("accept_language") or "zh-CN,zh;q=0.9"
    )
    if account.get("geoip") is not None:
        env["VIP_CLOAK_GEOIP"] = "1" if account.get("geoip") else "0"
    if account.get("cloakbrowser_license_key"):
        env["CLOAKBROWSER_LICENSE_KEY"] = str(account["cloakbrowser_license_key"])
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _kill_process_tree(pid):
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                check=False,
            )
        else:
            os.kill(pid, 9)
    except Exception as exc:
        logger.warning("结束登录进程树失败（pid=%s）：%s", pid, exc)


def _read_login_outcome(account_id, returncode, started_at):
    result = read_login_result(account_id) or {}
    try:
        result_at = float(result.get("at") or 0)
    except (TypeError, ValueError):
        result_at = 0
    # 结果文件可能是上一次登录留下的：旧的 "ok" 不能当成本次成功
    if result_at < (started_at - 1.0):
        result = {}
    status = str(result.get("status") or "").strip()
    if not status:
        status = "ok" if returncode == 0 else "failure"
        result = {"status": status, "exit_code": returncode}
    return status, result


def login_account(account, reason, force=False):
    if not AUTO_LOGIN:
        logger.error("账号 %s 需要登录，但 AUTO_LOGIN=False", account["id"])
        return False
    if not LOGIN_SCRIPT.exists():
        logger.error("找不到登录脚本：%s", LOGIN_SCRIPT)
        return False

    account_id = account["id"]
    entry = get_account_state(account_id)

    # 风控/人工状态：即使 force=True 也不允许自动重登
    if entry.get("block_kind") in ("tfs_punish", "manual") and not AUTO_UNBLOCK_TFS:
        logger.error(
            "账号 %s 处于 %s（%s），拒绝自动重登；请人工处理后运行 "
            "scripts/clear_account_risk.py --account %s",
            account_id,
            entry.get("block_kind"),
            entry.get("block_reason"),
            account_id,
        )
        return False

    if login_attempts_today(account_id) >= LOGIN_DAILY_LIMIT:
        logger.error(
            "账号 %s 今日登录次数已达上限（%s 次），不再自动登录",
            account_id,
            LOGIN_DAILY_LIMIT,
        )
        LOGIN_DEFERRED.add(account_id)
        return False

    if not force and not global_login_gap_ok():
        logger.error(
            "距离上次任意账号登录不足 %s 秒，暂不连续登录第二个账号",
            LOGIN_GLOBAL_GAP_SECONDS,
        )
        LOGIN_DEFERRED.add(account_id)
        return False

    now = time.time()
    last_attempt = LOGIN_ATTEMPTS.get(account_id, 0.0)
    if not force and now - last_attempt < LOGIN_COOLDOWN:
        logger.error(
            "账号 %s 距离上次登录不到 %s 秒，暂不重复打开浏览器",
            account_id,
            LOGIN_COOLDOWN,
        )
        LOGIN_DEFERRED.add(account_id)
        return False
    LOGIN_ATTEMPTS[account_id] = now
    LOGIN_DEFERRED.discard(account_id)
    record_login_attempt(account_id)

    set_active_account(account_id)
    login_started_at = now - 1.0
    logger.warning(
        "账号 %s（%s）开始登录，原因：%s",
        account_id,
        account["username"],
        reason,
    )

    login_env = _login_env(account)
    log_path = (
        Path(__file__).resolve().parent
        / "logs"
        / f"login_{account_id}_{datetime.now(BEIJING_TZ).strftime('%Y%m%d_%H%M%S')}.log"
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)

    stdout = ""
    stderr = ""
    returncode = None
    try:
        process = subprocess.Popen(
            [sys.executable, str(LOGIN_SCRIPT)],
            cwd=str(LOGIN_SCRIPT.parent),
            env=login_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            stdout, stderr = process.communicate(timeout=LOGIN_TIMEOUT)
        except subprocess.TimeoutExpired:
            _kill_process_tree(process.pid)
            stdout, stderr = process.communicate()
            message = f"登录脚本超过 {LOGIN_TIMEOUT} 秒"
            logger.error("账号 %s %s", account_id, message)
            record_login_result(
                account_id,
                False,
                message,
                status="timeout",
                exit_code=-1,
            )
            block_account(account_id, 1800, message, kind="network")
            STATS["login_failures"] += 1
            return False
        returncode = process.returncode
    except OSError as exc:
        message = f"启动登录脚本失败：{exc}"
        logger.error("账号 %s %s", account_id, message)
        record_login_result(
            account_id,
            False,
            message,
            status="config_error",
            exit_code=-1,
        )
        STATS["login_failures"] += 1
        return False
    finally:
        output = (stdout or "") + ("\n--- STDERR ---\n" + stderr if stderr else "")
        if output.strip():
            try:
                log_path.write_text(output, encoding="utf-8")
                logger.info("登录脚本输出已写入：%s", log_path)
            except OSError as exc:
                logger.warning("写入登录日志失败：%s", exc)
            lines = [line for line in output.strip().splitlines() if line.strip()]
            for line in lines[-30:]:
                logger.info("[登录脚本] %s", line)

    status, outcome = _read_login_outcome(
        account_id, returncode, login_started_at
    )
    exit_code = outcome.get("exit_code", returncode)
    message = str(outcome.get("message") or f"登录状态：{status}")
    logger.warning(
        "账号 %s 登录结束：status=%s exit=%s message=%s",
        account_id,
        status,
        exit_code,
        message,
    )

    if status in ("profile_locked", "config_error"):
        # 登录根本没有执行（另一个进程占用 profile / 配置问题），不能按账号失败处理
        logger.error(
            "账号 %s 登录未执行（%s）：%s；不记入账号失败，稍后重试",
            account_id,
            status,
            message,
        )
        LOGIN_DEFERRED.add(account_id)
        return False

    if status == "ok":
        if not load_cookies_from_file(min_saved_at=login_started_at):
            message = "登录脚本报告成功，但没有生成可用的新 cookies"
            logger.error("账号 %s %s", account_id, message)
            record_login_result(
                account_id,
                False,
                message,
                status="failure",
                exit_code=exit_code,
            )
            block_account(account_id, 1800, message, kind="login_failure")
            STATS["login_failures"] += 1
            return False

        record_login_result(
            account_id,
            True,
            status="ok",
            exit_code=exit_code,
        )
        STATS["relogins"] += 1
        logger.info("账号 %s 登录成功，cookies 已刷新", account_id)
        grace = max(0, POST_LOGIN_GRACE_SECONDS)
        if grace:
            logger.info("登录成功后先停顿 %s 秒再做业务验证", grace)
            time.sleep(grace)
        return True

    seconds, kind, default_reason = LOGIN_STATUS_BLOCKS.get(
        status,
        (1800, "login_failure", message),
    )
    reason_text = f"{default_reason}：{message}" if message else default_reason
    if seconds > 0:
        block_account(account_id, seconds, reason_text, kind=kind)
    record_login_result(
        account_id,
        False,
        reason_text,
        status=status,
        exit_code=exit_code,
    )
    STATS["login_failures"] += 1
    return False


def ensure_cookies():
    account = get_active_account()
    if not account:
        raise AuthExpired("账号池没有可用账号")
    set_active_account(account["id"], persist=False)

    if load_cookies_from_file():
        return

    if AUTO_LOGIN and login_account(account, "启动时没有可用 cookies"):
        return

    if (
        get_account_state(account["id"]).get("block_kind") == "tfs_punish"
        and not TFS_AUTO_RECOVER
    ):
        raise AuthExpired(
            f"账号 {account['id']} 登录阶段被 TFS 风控；默认不换号重试"
        )

    other = switch_to_next_account(account["id"], "当前账号没有可用 cookies")
    if not other and AUTO_LOGIN:
        block_account(
            account["id"],
            LOGIN_FAILURE_BLOCK_SECONDS,
            "启动登录失败且没有其他可用账号",
        )
        other = wait_for_available_account("启动登录失败后全部账号不可用")
    if other:
        if load_cookies_from_file():
            return
        if AUTO_LOGIN and login_account(other, "启动时切换到备用账号"):
            return
        if (
            get_account_state(other["id"]).get("block_kind") == "tfs_punish"
            and not TFS_AUTO_RECOVER
        ):
            raise AuthExpired(
                f"账号 {other['id']} 登录阶段被 TFS 风控；默认不继续换号"
            )

    raise AuthExpired("启用账号都没有可用的 cookies，启动失败")


def startup_ensure_data_access():
    """启动时逐个账号验证“能真正取到数据”，全部失败则停止程序。

    流程（默认 TFS 硬停）：
      1. 跳过 tfs_punish/manual 状态的账号；
      2. 有 cookies 就先用现有 cookies 取一次数据：
           - 成功 -> 启动完成
           - 被 TFS 风控 -> 标记 tfs_punish 并抛 AuthExpired（不换号重放）
           - cookies 过期/异常 -> 自动登录本账号拿新 cookies 再验证
      3. 登录阶段出现 TFS -> 标记并停止；普通失败才继续下一个账号；
      4. 所有账号都不行 -> 抛 AuthExpired，主程序停止运行。
      只有 VIP_TFS_AUTO_RECOVER=1 才保留旧的换号行为。
    """
    order = enabled_accounts_from_active()
    if not order:
        raise AuthExpired("账号池没有可用账号")

    for account in order:
        account_id = account["id"]
        entry = get_account_state(account_id)
        if (
            entry.get("block_kind") in ("tfs_punish", "manual")
            and not AUTO_UNBLOCK_TFS
        ):
            logger.warning(
                "账号 %s 处于 %s（%s），跳过启动验证；如需恢复请人工确认解封后"
                "运行 scripts/clear_account_risk.py --account %s",
                account_id,
                entry.get("block_kind"),
                entry.get("block_reason"),
                account_id,
            )
            continue
        set_active_account(account_id)
        logger.info(
            "启动验证账号 %s（%s）：先用现有 cookies 取一次数据……",
            account_id,
            account["username"],
        )

        if load_cookies_from_file():
            status = verify_data_access()
            if status == "ok":
                unblock_account(account_id)
                LAST_SUCCESS_AT[account_id] = time.time()
                logger.info("账号 %s 现有 cookies 可正常取数，启动完成", account_id)
                return True
            if status == "tfs":
                block_account(
                    account_id,
                    TFS_PUNISH_BLOCK_SECONDS,
                    "启动验证被 TFS 风控",
                    kind="tfs_punish",
                )
                if not TFS_AUTO_RECOVER:
                    logger.error(
                        "账号 %s 现有 cookies 被 TFS 风控；按策略停止启动验证，"
                        "不再换号重放。请更换账号/环境或等待解封。",
                        account_id,
                    )
                    raise AuthExpired(
                        f"账号 {account_id} 被 TFS 风控；默认不自动换号重登"
                    )
                logger.warning(
                    "账号 %s 现有 cookies 被 TFS 风控，按 VIP_TFS_AUTO_RECOVER=1 继续下一个账号",
                    account_id,
                )
                continue
            logger.warning(
                "账号 %s 现有 cookies 无法取数（%s），尝试自动登录刷新",
                account_id,
                status,
            )

        if not AUTO_LOGIN:
            logger.warning(
                "账号 %s 需要登录，但 AUTO_LOGIN=False，换下一个账号", account_id
            )
            continue

        if not login_account(account, "启动验证需要刷新 cookies"):
            if account_id in LOGIN_DEFERRED:
                LOGIN_DEFERRED.discard(account_id)
                logger.warning(
                    "账号 %s 本次登录被延后（今日次数/全局间隔/其他登录进程占用），"
                    "不按账号失败处理；请稍后再运行，或先完成手动登录",
                    account_id,
                )
                continue
            login_kind = get_account_state(account_id).get("block_kind")
            logger.warning("账号 %s 自动登录失败（%s）", account_id, login_kind)
            block_account(
                account_id,
                LOGIN_FAILURE_BLOCK_SECONDS,
                "启动验证时自动登录失败",
            )
            if login_kind == "tfs_punish" and not TFS_AUTO_RECOVER:
                logger.error(
                    "账号 %s 登录阶段被 TFS 风控；按策略停止，不再切换下一个账号",
                    account_id,
                )
                raise AuthExpired(
                    f"账号 {account_id} 登录阶段被 TFS 风控；默认不跨号重试"
                )
            continue

        status = verify_data_access()
        if status == "ok":
            unblock_account(account_id)
            LAST_SUCCESS_AT[account_id] = time.time()
            logger.info("账号 %s 新 cookies 可正常取数，启动完成", account_id)
            return True

        logger.warning(
            "账号 %s 新 cookies 仍无法取数（%s），换下一个账号",
            account_id,
            status,
        )
        if status == "tfs":
            block_account(
                account_id,
                TFS_PUNISH_BLOCK_SECONDS,
                "重新登录后仍被 TFS 风控",
                kind="tfs_punish",
            )
            if not TFS_AUTO_RECOVER:
                logger.error(
                    "账号 %s 重新登录后仍被 TFS 风控；按策略停止，不再继续换号。",
                    account_id,
                )
                raise AuthExpired(
                    f"账号 {account_id} 重新登录后仍被 TFS 风控"
                )
        else:
            block_account(
                account_id,
                LOGIN_FAILURE_BLOCK_SECONDS,
                f"新 cookies 取数验证失败：{status}",
            )

    raise AuthExpired("所有启用账号都无法获取数据，程序停止")


def recover_from_tfs(account, reason):
    global LAST_FORCE_REFRESH_AT

    account_id = account["id"]
    enabled_accounts = ordered_enabled_accounts(after_id=account_id)
    now = time.time()
    streak = TFS_STREAK.get(account_id, 0) + 1
    TFS_STREAK[account_id] = streak
    last_success = LAST_SUCCESS_AT.get(account_id, 0)
    recent_success = (
        last_success > 0
        and now - last_success <= ACCOUNT_STICKY_SECONDS
    )
    if (
        streak < max(1, TFS_SWITCH_THRESHOLD)
        and recent_success
    ):
        logger.warning(
            "账号 %s 最近成功获取过数据，先不切换，"
            "等待后重试同一请求（连续 TFS %s/%s）",
            account_id,
            streak,
            max(1, TFS_SWITCH_THRESHOLD),
        )
        time.sleep(random.uniform(1.5, 3.0))
        return True

    logger.warning(
        "账号 %s 被 TFS 风控，进入 %s 秒冷却",
        account_id,
        RISK_BLOCK_SECONDS,
    )
    block_account(account_id, RISK_BLOCK_SECONDS, reason)
    TFS_FAILED_ACCOUNTS.add(account_id)
    if account_id not in TFS_FAILED_ORDER:
        TFS_FAILED_ORDER.append(account_id)

    # 第一阶段：按轮换顺序切换还没失败过的启用账号，尝试它们现有 cookies。
    for other in enabled_accounts:
        if other["id"] in TFS_FAILED_ACCOUNTS:
            continue
        logger.warning(
            "TFS 切换：%s -> %s，先尝试现有 cookies",
            account_id,
            other["id"],
        )
        STATS["account_switches"] += 1
        set_active_account(other["id"])
        if load_cookies_from_file():
            unblock_account(other["id"])
            return True
        if AUTO_LOGIN and login_account(other, "TFS 切换后没有可用 cookies"):
            return True
        TFS_FAILED_ACCOUNTS.add(other["id"])
        if other["id"] not in TFS_FAILED_ORDER:
            TFS_FAILED_ORDER.append(other["id"])
        block_account(
            other["id"],
            LOGIN_FAILURE_BLOCK_SECONDS,
            "TFS 切换后没有可用 cookies",
        )

    if not all(
        item["id"] in TFS_FAILED_ACCOUNTS for item in enabled_accounts
    ):
        return False

    # 第二阶段：启用了自动登录时，所有启用账号都不可用则逐个重新登录获取新 cookies。
    if AUTO_LOGIN:
        if time.time() - LAST_FORCE_REFRESH_AT < FORCE_REFRESH_COOLDOWN:
            logger.warning(
                "距离上次强制刷新不到 %s 秒，跳过重复登录，进入风控等待",
                FORCE_REFRESH_COOLDOWN,
            )
        else:
            LAST_FORCE_REFRESH_AT = time.time()
            logger.warning("所有启用账号都 TFS，开始逐个重新登录刷新 cookies")
            refresh_accounts = []
            for failed_id in TFS_FAILED_ORDER:
                target = get_account(failed_id)
                if target and target.get("enabled", True):
                    refresh_accounts.append(target)
            for target in enabled_accounts:
                if target["id"] not in TFS_FAILED_ORDER:
                    refresh_accounts.append(target)

            for target in refresh_accounts:
                logger.warning(
                    "强制刷新账号 %s（%s）",
                    target["id"],
                    target["username"],
                )
                set_active_account(target["id"])
                if not login_account(
                    target,
                    "所有账号 TFS 后重新登录刷新 cookies",
                    force=True,
                ):
                    block_account(
                        target["id"],
                        LOGIN_FAILURE_BLOCK_SECONDS,
                        "强制刷新 cookies 失败",
                    )
                    continue

                # 新 cookies 也要真正验证一次能否取到数据
                status = verify_data_access()
                if status == "ok":
                    unblock_account(target["id"])
                    return True
                if status == "tfs":
                    logger.warning(
                        "账号 %s 重新登录后仍被 TFS 风控，冷却 1 小时",
                        target["id"],
                    )
                    block_account(
                        target["id"],
                        TFS_RELOGIN_BLOCK_SECONDS,
                        "重新登录后仍被 TFS 风控，冷却 1 小时",
                    )
                else:
                    block_account(
                        target["id"],
                        LOGIN_FAILURE_BLOCK_SECONDS,
                        f"重新登录后取数验证失败：{status}",
                    )

    # 第三阶段：等待风控冷却结束后恢复可用账号。
    waited = wait_for_available_account("所有启用账号处于风控冷却，等待恢复")
    if not waited:
        return False

    set_active_account(waited["id"])
    if not AUTO_LOGIN:
        logger.info("风控冷却结束，重新加载账号 %s 现有 cookies 继续尝试", waited["id"])
        if load_cookies_from_file():
            TFS_FAILED_ACCOUNTS.clear()
            TFS_FAILED_ORDER.clear()
            unblock_account(waited["id"])
            return True
        return False

    logger.warning("风控等待后重新登录账号 %s", waited["id"])
    if login_account(
        waited,
        "风控等待后重新登录刷新 cookies",
        force=True,
    ):
        unblock_account(waited["id"])
        return True

    block_account(
        waited["id"],
        LOGIN_FAILURE_BLOCK_SECONDS,
        "风控等待后刷新 cookies 失败",
    )
    return False


def recover_session(reason, is_tfs=False):
    account = get_active_account()
    if not account:
        return False

    if is_tfs:
        if TFS_AUTO_RECOVER:
            return recover_from_tfs(account, reason)
        # 默认策略：TFS 是「账号+设备+IP+历史行为」的判定，换号/重登只会加深关联
        block_account(
            account["id"],
            TFS_PUNISH_BLOCK_SECONDS,
            reason,
            kind="tfs_punish",
        )
        logger.error(
            "TFS 风控：账号 %s 硬停，本轮不再换号、不再自动重登。"
            "请等待解封或更换账号/环境。",
            account["id"],
        )
        return False

    if not AUTO_LOGIN:
        block_account(account["id"], LOGIN_FAILURE_BLOCK_SECONDS, reason)
        switched = switch_to_next_account(account["id"], reason)
        if not switched:
            return False
        return load_cookies_from_file()

    if login_account(account, reason):
        return True

    other = first_available_account(exclude_id=account["id"])
    if not other:
        return False

    if should_switch_account(account["id"]):
        block_account(
            account["id"],
            LOGIN_FAILURE_BLOCK_SECONDS,
            f"{LOGIN_FAILURE_WINDOW} 次登录失败 {recent_login_failures(account['id'])} 次",
        )
        logger.warning(
            "账号 %s 最近 %s 次登录失败 %s 次，切换备用账号",
            account["id"],
            LOGIN_FAILURE_WINDOW,
            recent_login_failures(account["id"]),
        )
    elif not account_has_valid_cookies(other):
        logger.error(
            "账号 %s 登录失败，但备用账号也没有可用 cookies；等待下次运行",
            account["id"],
        )
        return False

    switched = switch_to_next_account(account["id"], reason)
    if not switched:
        return False
    if load_cookies_from_file():
        return True
    return login_account(switched, "登录失败后切换账号")


def init_mongo():
    try:
        client.admin.command("ping")
    except PyMongoError as exc:
        logger.error("MongoDB 连接失败：%s", exc)
        logger.error(
            "请检查 MONGO_URI、用户名密码和 authSource。root 用户通常使用 authSource=admin。"
        )
        raise SystemExit(1)

    categories_col.create_index(
        "category_id", unique=True, name="uniq_category_id"
    )
    brands_col.create_index(
        [("category_id", ASCENDING), ("brand_id", ASCENDING)],
        unique=True,
        name="uniq_category_brand",
    )
    brands_col.create_index("brand_id", name="idx_brand_id")
    products_col.create_index(
        [
            ("pid", ASCENDING),
            ("category_id", ASCENDING),
            ("brand_id", ASCENDING),
        ],
        unique=True,
        name="uniq_product_listing",
    )
    products_col.create_index(
        [("category_id", ASCENDING), ("brand_id", ASCENDING)],
        name="idx_category_brand",
    )
    products_col.create_index("pid", name="idx_pid")
    products_col.create_index("brand_id", name="idx_brand_id")
    products_col.create_index("updated_at", name="idx_updated_at")
    crawl_progress_col.create_index(
        [("category_id", ASCENDING), ("brand_id", ASCENDING)],
        unique=True,
        name="uniq_progress_brand",
    )
    crawl_progress_col.create_index("status", name="idx_progress_status")
    crawl_progress_col.create_index("updated_at", name="idx_progress_updated")

    logger.info("MongoDB 已连接，数据库：%s", MONGO_DB)


def bulk_upsert(collection, operations, label):
    if not operations:
        return None
    try:
        result = collection.bulk_write(operations, ordered=False)
    except BulkWriteError as exc:
        errors = exc.details.get("writeErrors", [])
        logger.error("%s 批量写入失败，错误数：%s", label, len(errors))
        for error in errors[:3]:
            logger.error("写入错误示例：%s", error)
        raise

    logger.debug(
        "%s：新增 %s，匹配 %s，修改 %s",
        label,
        result.upserted_count,
        result.matched_count,
        result.modified_count,
    )
    return result


def save_categories(categories):
    now = beijing_now()
    operations = []
    for category in categories:
        category_id = str(category["category_id"])
        operations.append(
            UpdateOne(
                {"category_id": category_id},
                {
                    "$set": {
                        "category_id": category_id,
                        "name": category.get("name", ""),
                        "level1": category.get("level1", ""),
                        "level2": category.get("level2", ""),
                        "level3": category.get("level3", ""),
                        "path": category.get("path", []),
                        "hierarchy_id": category.get("hierarchy_id"),
                        "root_category_id": category.get("root_category_id"),
                        "updated_at": now,
                    },
                    "$setOnInsert": {"created_at": now},
                },
                upsert=True,
            )
        )
    bulk_upsert(categories_col, operations, "分类写入")


def save_brands(category, brands):
    now = beijing_now()
    operations = []
    for brand_id, brand_name in brands:
        brand_id = str(brand_id)
        operations.append(
            UpdateOne(
                {
                    "category_id": category["category_id"],
                    "brand_id": brand_id,
                },
                {
                    "$set": {
                        "category_id": category["category_id"],
                        "brand_id": brand_id,
                        "name": brand_name,
                        "category_path": category.get("path", []),
                        "active": True,
                        "last_seen_at": now,
                        "updated_at": now,
                    },
                    "$setOnInsert": {"created_at": now},
                },
                upsert=True,
            )
        )
    bulk_upsert(brands_col, operations, "品牌写入")


def parse_money(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace("¥", "").replace("￥", "").replace(",", "").strip()
    match = re.search(r"\d+(?:\.\d+)?", text)
    if not match:
        return None
    number = float(match.group())
    if "万" in text:
        number *= 10000
    return number


def normalize_product(item, category, brand_id, brand_name):
    if not isinstance(item, dict):
        return None
    # 列表接口返回的 pid 在商品接口里叫 productId；两者是同一个商品 ID
    pid = str(
        item.get("productId") or item.get("pid") or item.get("spuId") or ""
    ).strip()
    if not pid:
        return None

    price_block = item.get("price")
    if not isinstance(price_block, dict):
        price_block = {}
    sale_price = price_block.get("salePrice")
    market_price = price_block.get("marketPrice")

    return {
        "pid": pid,
        "title": str(item.get("title") or "").strip(),
        "short_title": str(item.get("shortTitle") or "").strip(),
        "price": sale_price,
        "price_value": parse_money(sale_price),
        "market_price": market_price,
        "market_price_value": parse_money(market_price),
        "discount": price_block.get("saleDiscount"),
        "spu_id": str(item.get("spuId") or "").strip() or None,
        "sku_id": str(item.get("skuId") or "").strip() or None,
        "brand_id": str(brand_id),
        "brand_name": brand_name,
        "brand_internal_id": str(item.get("brandId") or "").strip() or None,
        "brand_store_sn": str(item.get("brandStoreSn") or "").strip() or None,
        "brand_show_name": str(item.get("brandShowName") or "").strip() or None,
        "category_id": category["category_id"],
        "category_internal_id": str(item.get("categoryId") or "").strip() or None,
        "category_path": category.get("path", []),
        "image": item.get("smallImage") or item.get("squareImage"),
        "square_image": item.get("squareImage"),
        "brand_logo": item.get("logo"),
        "status": item.get("status"),
        # 三级标签的 category_id 实际就是列表接口的 rule_id
        "source_rule_id": category["category_id"],
    }


def save_products(products):
    if not products:
        return 0

    # 同一批次里如果有重复 pid，只保留一条，避免同批次唯一索引冲突
    unique_products = {}
    for doc in products:
        key = (doc["pid"], doc["category_id"], doc["brand_id"])
        unique_products[key] = doc

    now = beijing_now()
    operations = []
    for doc in unique_products.values():
        operations.append(
            UpdateOne(
                {
                    "pid": doc["pid"],
                    "category_id": doc["category_id"],
                    "brand_id": doc["brand_id"],
                },
                {
                    "$set": {**doc, "updated_at": now},
                    "$setOnInsert": {"created_at": now},
                },
                upsert=True,
            )
        )

    bulk_upsert(products_col, operations, "商品写入")
    count = len(unique_products)
    STATS["products"] += count
    return count


def get_crawl_progress(category_id, brand_id):
    return crawl_progress_col.find_one(
        {
            "category_id": str(category_id),
            "brand_id": str(brand_id),
        }
    )


def save_crawl_progress(
    category,
    brand_id,
    brand_name,
    goods_count,
    next_offset,
    status,
    error=None,
):
    now = beijing_now()
    crawl_progress_col.update_one(
        {
            "category_id": category["category_id"],
            "brand_id": str(brand_id),
        },
        {
            "$set": {
                "category_id": category["category_id"],
                "brand_id": str(brand_id),
                "category_path": category.get("path", []),
                "brand_name": brand_name,
                "goods_count": int(goods_count),
                "next_offset": int(next_offset),
                "status": status,
                "last_error": error,
                "timezone": "Asia/Shanghai",
                "updated_at": now,
            },
            "$setOnInsert": {"created_at": now},
        },
        upsert=True,
    )


def start_run():
    return scrape_runs_col.insert_one(
        {
            "started_at": beijing_now(),
            "status": "running",
            "timezone": "Asia/Shanghai",
            "stats": dict(STATS),
        }
    ).inserted_id


def finish_run(run_id, status, error=None):
    scrape_runs_col.update_one(
        {"_id": run_id},
        {
            "$set": {
                "finished_at": beijing_now(),
                "status": status,
                "stats": dict(STATS),
                "error": error[:2000] if error else None,
            }
        },
    )


# ---------------------------------------------------------------------------
# 接口请求
# ---------------------------------------------------------------------------
SUCCESS_CODES = {0, 1, 200, "0", "1", "200", None}
AUTH_KEYWORDS = (
    "登录",
    "登陆",
    "未登录",
    "请登录",
    "登录失效",
    "会话失效",
    "过期",
    "验证码",
    "安全验证",
    "风险",
    "封禁",
    "冻结",
    "captcha",
    "forbidden",
    "access denied",
    "request blocked",
    "risk control",
)


def is_tfs_block(data):
    if not isinstance(data, dict):
        return False
    if data.get("code") == 11000:
        return True
    return "forbidden by tfs" in str(data.get("msg") or "").lower()


def looks_like_auth_failure(response, text, data=None):
    if response.status_code in (401, 403, 412, 920):
        return True

    final_url = str(getattr(response, "url", ""))
    if "passport.vip.com" in final_url:
        return True

    sample = (text or "")[:3000]
    lower = sample.lower()
    if "passport.vip.com" in lower or "请登录" in sample or "登录已失效" in sample:
        return True

    if isinstance(data, dict):
        # 唯品会 TFS 风控拦截：{"code": 11000, "msg": "Forbidden by TFS"}
        if is_tfs_block(data):
            return True

        message = str(data.get("msg") or "")
        message_lower = message.lower()
        has_auth_word = any(
            keyword.lower() in message_lower for keyword in AUTH_KEYWORDS
        )
        if has_auth_word and (
            data.get("code") not in SUCCESS_CODES or not data.get("data")
        ):
            return True

    if isinstance(data, dict) and data.get("data"):
        return False

    return any(
        keyword in lower
        for keyword in (
            "captcha",
            "forbidden",
            "access denied",
            "request blocked",
            "risk control",
        )
    )


def current_user_id():
    """只使用当前账号的真实身份；缺失时拒绝请求，不再回退静态值。"""
    value = cookies.get("VipRUID") or cookies.get("vip_sec_fp_vid")
    if not value:
        raise IdentityMissing(
            "当前账号 cookies 缺少 VipRUID/vip_sec_fp_vid，不能伪造 user_id"
        )
    return str(value)


def current_mars_cid():
    value = cookies.get("mars_cid")
    if not value:
        raise IdentityMissing(
            "当前账号 cookies 缺少 mars_cid；请用新版 vip_login.py 重新登录"
        )
    return str(value)


def current_tfs_token():
    value = cookies.get("tfs_fp_token")
    if not value:
        raise IdentityMissing(
            "当前账号 cookies 缺少 tfs_fp_token；不要用旧 token 或空值顶替，"
            "请重新登录"
        )
    return str(value)


def sync_request_params(params):
    if not isinstance(params, dict):
        return params
    synced = dict(params)
    if "user_id" in synced:
        synced["user_id"] = current_user_id()
    if "uid" in synced:
        synced["uid"] = current_user_id()
    if "mars_cid" in synced:
        synced["mars_cid"] = current_mars_cid()
    if "tfs_fp_token" in synced:
        synced["tfs_fp_token"] = current_tfs_token()
    if "warehouse" in synced and cookies.get("vip_wh"):
        synced["warehouse"] = cookies["vip_wh"]
    if "fdc_area_id" in synced:
        area_id = cookies.get("pc_fdc_area_id") or cookies.get("vip_city_code")
        if area_id:
            synced["fdc_area_id"] = area_id
    if "province_id" in synced and cookies.get("vip_province"):
        synced["province_id"] = cookies["vip_province"]
    if "wap_consumer" in synced and cookies.get("user_class"):
        synced["wap_consumer"] = cookies["user_class"]
    if "width" in synced or "height" in synced:
        width, height = current_viewport()
        if "width" in synced:
            synced["width"] = width
        if "height" in synced:
            synced["height"] = height
    if "_" in synced:
        synced["_"] = str(int(time.time() * 1000))
    return synced


def persist_runtime_cookies(force=False):
    """把运行中轮换的 cookie（tfs_fp_token/tfs_c 等）写回当前账号快照。"""
    global PERSIST_COOKIE_COUNTER, COOKIE_DIRTY
    if not cookies:
        return
    PERSIST_COOKIE_COUNTER += 1
    if not force and not COOKIE_DIRTY and PERSIST_COOKIE_COUNTER % 10 != 0:
        return

    payload = read_cookie_payload() or {"cookies": []}
    raw_items = payload.get("cookies")
    items = raw_items if isinstance(raw_items, list) else []
    by_name = {
        str(item.get("name")): item
        for item in items
        if isinstance(item, dict) and item.get("name")
    }

    changed = False
    for name, value in cookies.items():
        item = by_name.get(name)
        if item is None:
            items.append(
                {
                    "name": name,
                    "value": value,
                    "domain": ".vip.com",
                    "path": "/",
                }
            )
            changed = True
        elif item.get("value") != value:
            item["value"] = value
            changed = True

    COOKIE_DIRTY = False
    if changed:
        payload["cookies"] = items
        try:
            write_json_atomic(COOKIE_FILE, payload)
        except Exception as exc:
            logger.warning("写回运行 cookie 失败：%s", exc)


def _request_json_once(url, params, retries=3):
    global COOKIE_DIRTY
    last_error = None
    client = HTTP_CLIENT or refresh_http_client()
    if client is None:
        raise AuthFailure("没有可用的 HTTP 客户端（账号池为空）")
    account = get_active_account() or {}
    req_headers = build_http_headers(account, url, client.backend)

    for attempt in range(1, retries + 1):
        pace_request()
        try:
            req_params = sync_request_params(params)
        except IdentityMissing as exc:
            raise AuthFailure(str(exc)) from exc

        try:
            response = client.get(
                url,
                params=req_params,
                cookies=dict(cookies),
                headers=req_headers,
                timeout=20,
            )
        except Exception as exc:
            last_error = exc
            logger.warning("请求失败（%s/%s）：%s", attempt, retries, exc)
            if attempt < retries:
                time.sleep(random.uniform(3.0, 8.0))
            continue

        if merge_response_cookies(cookies, response):
            COOKIE_DIRTY = True
        persist_runtime_cookies()

        text = response.text or ""
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "")
            try:
                wait_seconds = float(retry_after)
            except (TypeError, ValueError):
                wait_seconds = random.uniform(20, 40)
            wait_seconds = max(5.0, min(wait_seconds, 120.0))
            logger.warning("请求被限流（429），等待 %.0f 秒", wait_seconds)
            time.sleep(wait_seconds)
            last_error = RuntimeError("HTTP 429 Too Many Requests")
            continue

        try:
            data = response.json()
        except ValueError:
            if looks_like_auth_failure(response, text) or looks_like_risk_http(
                response.status_code, text
            ):
                risk_status = response.status_code in (403, 412, 920, 921)
                raise AuthFailure(
                    f"接口返回登录/风控页面（HTTP {response.status_code}）",
                    is_tfs=risk_status or "forbidden by tfs" in text.lower(),
                )

            last_error = ValueError(
                f"HTTP {response.status_code} 返回非 JSON：{text[:200]}"
            )
            logger.warning(
                "返回非 JSON（%s/%s）：HTTP %s %s",
                attempt,
                retries,
                response.status_code,
                text[:200],
            )
            if attempt < retries:
                time.sleep(random.uniform(2.0, 5.0))
            continue

        if looks_like_auth_failure(response, text, data):
            tfs_kind = classify_tfs(data)
            risk_status = response.status_code in (403, 412, 920, 921)
            is_tfs = bool(tfs_kind) or risk_status or looks_like_risk_http(
                response.status_code, text
            )
            if tfs_kind:
                reason = f"TFS 风控拦截（{tfs_kind}）"
            elif isinstance(data, dict) and data.get("msg"):
                reason = f"接口提示：{data.get('msg')}"
            else:
                reason = f"接口提示登录失效/被风控（HTTP {response.status_code}）"
            raise AuthFailure(reason, is_tfs=is_tfs)

        if response.status_code != 200:
            last_error = RuntimeError(
                f"HTTP {response.status_code}：{text[:200]}"
            )
            logger.warning(
                "HTTP %s（%s/%s）：%s",
                response.status_code,
                attempt,
                retries,
                text[:200],
            )
            if attempt < retries:
                time.sleep(random.uniform(2.0, 5.0))
            continue

        if not isinstance(data, dict) or "data" not in data:
            last_error = ValueError(f"返回格式异常：{str(data)[:200]}")
            logger.warning(
                "返回格式异常（%s/%s）：%s",
                attempt,
                retries,
                str(data)[:200],
            )
            if attempt < retries:
                time.sleep(random.uniform(2.0, 5.0))
            continue

        code = data.get("code")
        if code not in SUCCESS_CODES:
            logger.warning(
                "接口 code=%r msg=%r，继续尝试读取 data",
                code,
                data.get("msg"),
            )
        return data

    raise RuntimeError(f"请求重试 {retries} 次仍失败：{last_error}")


def request_json(url, params, retries=3):
    recoveries = 0
    # 普通登录失效最多恢复 1 次；TFS 默认直接硬停，不走换号循环
    max_recoveries = 1

    while True:
        try:
            result = _request_json_once(url, params, retries)
            active = get_active_account()
            if active:
                LAST_SUCCESS_AT[active["id"]] = time.time()
                TFS_STREAK[active["id"]] = 0
            TFS_FAILED_ACCOUNTS.clear()
            TFS_FAILED_ORDER.clear()
            return result
        except AuthFailure as exc:
            if exc.is_tfs and not TFS_AUTO_RECOVER:
                recover_session(exc.reason, is_tfs=True)
                raise AuthExpired(
                    f"TFS 风控：{exc.reason}；按策略停止本轮"
                    "（不换号、不重登、不自动打码）"
                ) from exc

            if recoveries >= max_recoveries:
                raise AuthExpired(
                    f"{exc.reason}；已经尝试恢复账号，仍无法继续"
                ) from exc

            logger.warning(
                "接口登录态/风控失败（%s），尝试恢复账号（%s/%s）",
                exc.reason,
                recoveries + 1,
                max_recoveries,
            )
            if not recover_session(exc.reason, is_tfs=exc.is_tfs):
                raise AuthExpired(
                    f"{exc.reason}；自动登录/切换账号失败"
                ) from exc

            recoveries += 1


def verify_data_access():
    """用当前 cookies 调一次轻量接口，验证能否真正取到数据。

    返回：
        'ok'    数据可正常获取
        'tfs'   被 TFS 风控
        'auth'  登录态失效/需要登录
        'error' 其他异常（网络/空数据）
    """
    params = {
        "app_name": "shop_pc",
        "app_version": "4.0",
        "warehouse": "VIP_HZ",
        "fdc_area_id": "104101101",
        "client": "pc",
        "mobile_platform": "1",
        "province_id": "104101",
        "api_key": "70f71280d5d547b2a7bb370a529aeea1",
        "user_id": "",
        "mars_cid": "",
        "wap_consumer": "b",
        "is_default_area": "1",
        "hierarchyId": CATEGORY_HIERARCHY_ID,
        "categoryId": CATEGORY_ROOT_ID,
        "clientFrom": "PC",
        "net": "wifi",
        "width": "",
        "height": "",
        "pcmpWidth": "750",
        "mobile_channel": "nature",
        "functions": "jumper",
        "_": str(int(time.time() * 1000)),
    }
    if not has_auth_cookie(cookies):
        return "auth"

    try:
        data = _request_json_once(CATEGORY_TAB_URL, params, retries=1)
    except AuthFailure as exc:
        status = "tfs" if exc.is_tfs else "auth"
        logger.warning("数据可用性验证失败（%s）：%s", status, exc.reason)
        return status
    except Exception as exc:
        logger.warning("数据可用性验证请求异常：%s", exc)
        return "error"

    if isinstance(data, dict) and data.get("data"):
        return "ok"
    logger.warning(
        "数据可用性验证返回空数据（code=%r, msg=%r）",
        data.get("code") if isinstance(data, dict) else None,
        data.get("msg") if isinstance(data, dict) else None,
    )
    return "error"


def base_rule_params(rule_id):
    return {
        "app_name": "shop_pc",
        "app_version": "4.0",
        "warehouse": "VIP_HZ",
        "fdc_area_id": "104101101",
        "client": "pc",
        "mobile_platform": "1",
        "province_id": "104101",
        "api_key": "70f71280d5d547b2a7bb370a529aeea1",
        "user_id": "",
        "mars_cid": "",
        "wap_consumer": "b",
        "is_default_area": "1",
        "mtmsRuleId": str(rule_id),
        "scene": "rule_stream",
        "sizeNames": "",
        "props": "",
        "vipService": "",
        "bigSaleTagIds": "",
        "filterStock": "0",
        "sort": "0",
        "salePlatform": "1",
        "tfs_fp_token": "",
    }


def get_goods_count(brand_id, rule_id):
    params = base_rule_params(rule_id)
    params.update(
        {
            "uid": "",
            "brandStoreSns": str(brand_id),
            "pageOffset": "0",
            "_": str(int(time.time() * 1000)),
        }
    )
    data = request_json(RANK_URL, params)
    total = (data.get("data") or {}).get("total", 0)
    try:
        return int(total)
    except (TypeError, ValueError):
        logger.warning("商品总数格式异常：%r", total)
        return 0


def get_id(page_count, brand_id, rule_id):
    params = base_rule_params(rule_id)
    params.update(
        {
            "uid": "",
            "brandStoreSns": str(brand_id),
            "pageOffset": str(page_count),
            "_": str(int(time.time() * 1000)),
        }
    )
    data = request_json(RANK_URL, params)
    products = (data.get("data") or {}).get("products") or []

    product_ids = []
    seen = set()
    for item in products:
        pid = str(item.get("pid") or "").strip()
        if pid and pid not in seen:
            seen.add(pid)
            product_ids.append(pid)

    return [
        product_ids[start : start + ID_BATCH_SIZE]
        for start in range(0, len(product_ids), ID_BATCH_SIZE)
        if product_ids[start : start + ID_BATCH_SIZE]
    ]


def get_products(id_chunks, category, brand_id, brand_name):
    params = {
        "app_name": "shop_pc",
        "app_version": "4.0",
        "warehouse": "VIP_HZ",
        "fdc_area_id": "104101101",
        "client": "pc",
        "mobile_platform": "1",
        "province_id": "104101",
        "api_key": "70f71280d5d547b2a7bb370a529aeea1",
        "user_id": "",
        "mars_cid": "",
        "wap_consumer": "b",
        "is_default_area": "1",
        "productIds": "",
        "scene": "rule_stream",
        "standby_id": "nature",
        "extParams": '{"stdSizeVids":"","preheatTipsVer":"3","couponVer":"v2","exclusivePrice":"1","iconSpec":"2x","ic2label":1,"superHot":1,"bigBrand":"1"}',
        "context": '{"615":"1","872":"1"}',
        "tfs_fp_token": "",
        "_": str(int(time.time() * 1000)),
    }

    total_saved = 0
    for chunk in id_chunks:
        if not chunk:
            continue
        params["productIds"] = ",".join(chunk)
        data = request_json(MODULE_URL, params)
        items = (data.get("data") or {}).get("products") or []

        docs = []
        for item in items:
            doc = normalize_product(item, category, brand_id, brand_name)
            if doc:
                docs.append(doc)

        total_saved += save_products(docs)

        if VERBOSE_PRODUCTS:
            for doc in docs:
                print(
                    f"品牌{doc['brand_name']}，{doc['pid']}，"
                    f"{doc['title']}，{doc['price']}"
                )

        time.sleep(random.uniform(CHUNK_SLEEP_MIN, max(CHUNK_SLEEP_MIN, CHUNK_SLEEP_MAX)))

    return total_saved


# ---------------------------------------------------------------------------
# 抓取流程
# ---------------------------------------------------------------------------
def get_brand_id_name(category_id):
    params = {
        "app_name": "shop_pc",
        "app_version": "4.0",
        "warehouse": "VIP_HZ",
        "fdc_area_id": "104101101",
        "client": "pc",
        "mobile_platform": "1",
        "province_id": "104101",
        "api_key": "70f71280d5d547b2a7bb370a529aeea1",
        "user_id": "",
        "mars_cid": "",
        "wap_consumer": "b",
        "is_default_area": "1",
        "mtmsRuleId": str(category_id),
        "fields": "brandStore,category,props,vipService",
        "categoryId": "",
        "brandStoreSns": "",
        "salePlatform": "1",
        "tfs_fp_token": "",
        "_": str(int(time.time() * 1000)),
    }
    data = request_json(FILTER_URL, params)
    brand_store = (data.get("data") or {}).get("brandStore") or []

    brands = {}
    for item in brand_store:
        if not isinstance(item, dict):
            continue
        brand_id = item.get("id")
        if brand_id is None:
            continue
        brands[str(brand_id)] = str(item.get("name") or "").strip()

    return list(brands.items())


def all_goods(
    goods_count,
    brand_id,
    brand_name,
    category,
    start_offset=0,
):
    rule_id = category["category_id"]
    total_pages = (goods_count + PAGE_SIZE - 1) // PAGE_SIZE
    logger.info(
        "品牌 %s 预计 %s 件，共 %s 页%s",
        brand_name,
        goods_count,
        total_pages,
        (
            f"，从 offset {start_offset} 继续"
            if start_offset > 0
            else ""
        ),
    )

    if start_offset >= goods_count:
        save_crawl_progress(
            category,
            brand_id,
            brand_name,
            goods_count,
            total_pages * PAGE_SIZE,
            "done",
        )
        logger.info("品牌 %s 的已有进度已到末尾，标记完成", brand_name)
        return

    start_page = start_offset // PAGE_SIZE
    for page_index in range(start_page, total_pages):
        page_count = page_index * PAGE_SIZE
        logger.info("正在获取第 %s/%s 页", page_index + 1, total_pages)
        id_chunks = get_id(page_count, brand_id, rule_id)
        if not id_chunks:
            raise RuntimeError(
                f"品牌 {brand_name} 第 {page_index + 1} 页没有返回商品 ID"
            )

        saved = get_products(id_chunks, category, brand_id, brand_name)
        STATS["pages"] += 1
        logger.info("第 %s 页完成，本页写入/更新 %s 条", page_index + 1, saved)
        save_crawl_progress(
            category,
            brand_id,
            brand_name,
            goods_count,
            (page_index + 1) * PAGE_SIZE,
            "running",
        )
        time.sleep(random.uniform(PAGE_SLEEP_MIN, max(PAGE_SLEEP_MIN, PAGE_SLEEP_MAX)))

    save_crawl_progress(
        category,
        brand_id,
        brand_name,
        goods_count,
        total_pages * PAGE_SIZE,
        "done",
    )
    logger.info("品牌 %s 抓取完成", brand_name)


def all_brand_content(category):
    rule_id = category["category_id"]
    category_path = " > ".join(category.get("path") or [category["category_id"]])
    logger.info("正在获取品牌：%s", category_path)
    # 轮换只在品牌/分类边界做，绝不在分页中途换号
    maybe_rotate_account()

    brands = get_brand_id_name(rule_id)
    logger.info("分类 %s 下找到 %s 个品牌", category_path, len(brands))
    if not brands:
        return

    save_brands(category, brands)

    brands_to_crawl = brands
    if MAX_BRANDS_PER_CATEGORY:
        brands_to_crawl = brands[:MAX_BRANDS_PER_CATEGORY]

    for index, (brand_id, brand_name) in enumerate(brands_to_crawl, 1):
        logger.info(
            "[%s/%s] 品牌：%s（%s）",
            index,
            len(brands_to_crawl),
            brand_name,
            brand_id,
        )
        try:
            progress = None
            if RESUME_CRAWL and not FORCE_RECRAWL:
                progress = get_crawl_progress(rule_id, brand_id)
                if progress and progress.get("status") == "done":
                    logger.info("品牌 %s 已完成，跳过", brand_name)
                    STATS["skipped_brands"] += 1
                    continue

            start_offset = 0
            if progress:
                start_offset = int(progress.get("next_offset") or 0)
            if start_offset > 0:
                STATS["resumed_brands"] += 1
                logger.info(
                    "检测到断点：品牌 %s 从 offset %s 继续",
                    brand_name,
                    start_offset,
                )

            goods_count = get_goods_count(brand_id, rule_id)
            if goods_count > 0:
                if (
                    SEED_PROGRESS_FROM_DB
                    and RESUME_CRAWL
                    and not FORCE_RECRAWL
                    and progress is None
                ):
                    db_count = products_col.count_documents(
                        {
                            "category_id": rule_id,
                            "brand_id": str(brand_id),
                        }
                    )
                    if db_count >= goods_count:
                        save_crawl_progress(
                            category,
                            brand_id,
                            brand_name,
                            goods_count,
                            (
                                (goods_count + PAGE_SIZE - 1)
                                // PAGE_SIZE
                            )
                            * PAGE_SIZE,
                            "done",
                        )
                        logger.info(
                            "数据库已有 %s/%s 件，品牌 %s 标记完成并跳过",
                            db_count,
                            goods_count,
                            brand_name,
                        )
                        STATS["skipped_brands"] += 1
                        STATS["brands"] += 1
                        time.sleep(random.uniform(BRAND_SLEEP_MIN, max(BRAND_SLEEP_MIN, BRAND_SLEEP_MAX)))
                        continue

                all_goods(
                    goods_count,
                    brand_id,
                    brand_name,
                    category,
                    start_offset=start_offset,
                )
            else:
                logger.warning("品牌 %s 没有返回商品总数，跳过", brand_name)
            STATS["brands"] += 1
        except AuthExpired:
            raise
        except Exception:
            STATS["errors"] += 1
            logger.exception("品牌抓取失败：%s（%s）", brand_name, brand_id)

        time.sleep(random.uniform(BRAND_SLEEP_MIN, max(BRAND_SLEEP_MIN, BRAND_SLEEP_MAX)))


def thread_type_data():
    params = {
        "app_name": "shop_pc",
        "app_version": "4.0",
        "warehouse": "VIP_HZ",
        "fdc_area_id": "104101101",
        "client": "pc",
        "mobile_platform": "1",
        "province_id": "104101",
        "api_key": "70f71280d5d547b2a7bb370a529aeea1",
        "user_id": "",
        "mars_cid": "",
        "wap_consumer": "b",
        "is_default_area": "1",
        "hierarchyId": CATEGORY_HIERARCHY_ID,
        "categoryId": CATEGORY_ROOT_ID,
        "clientFrom": "PC",
        "net": "wifi",
        "width": "",
        "height": "",
        "pcmpWidth": "750",
        "mobile_channel": "nature",
        "functions": "jumper",
        "_": str(int(time.time() * 1000)),
    }
    data = request_json(CATEGORY_TAB_URL, params)

    categories = []
    seen = set()
    section_list = ((data.get("data") or {}).get("data") or {}).get("sectionList") or []
    for section in section_list:
        category = section.get("category") or {}
        for child in category.get("children") or []:
            category_id = str(child.get("categoryId") or "").strip()
            if not category_id or category_id in seen:
                continue
            seen.add(category_id)

            ext_data = child.get("ext_data") or {}
            level1 = str(ext_data.get("1st_cat_title") or "").strip()
            level2 = str(ext_data.get("2nd_cat_title") or "").strip()
            level3 = str(ext_data.get("3rd_cat_title") or "").strip()
            name = level3 or str(child.get("name") or "").strip() or category_id
            path = [item for item in (level1, level2, level3) if item]
            if not path:
                path = [name]

            categories.append(
                {
                    "category_id": category_id,
                    "name": name,
                    "level1": level1,
                    "level2": level2,
                    "level3": level3,
                    "path": path,
                    "hierarchy_id": CATEGORY_HIERARCHY_ID,
                    "root_category_id": CATEGORY_ROOT_ID,
                }
            )

    return categories


def thread_products_all_data():
    categories = thread_type_data()
    if not categories:
        raise RuntimeError("没有获取到三级分类，请检查 cookies 是否过期")

    STATS["categories"] = len(categories)
    save_categories(categories)
    logger.info("共获取 %s 个三级标签", len(categories))

    categories_to_crawl = categories
    if MAX_CATEGORIES:
        categories_to_crawl = categories[:MAX_CATEGORIES]

    for index, category in enumerate(categories_to_crawl, 1):
        category_path = " > ".join(category.get("path") or [category["category_id"]])
        logger.info("=" * 70)
        logger.info("[%s/%s] %s", index, len(categories_to_crawl), category_path)
        maybe_rotate_account()
        try:
            all_brand_content(category)
        except AuthExpired:
            raise
        except Exception:
            STATS["errors"] += 1
            logger.exception("分类抓取失败：%s", category_path)
        time.sleep(random.uniform(BRAND_SLEEP_MIN, max(BRAND_SLEEP_MIN, BRAND_SLEEP_MAX)))

    logger.info(
        "抓取结束：分类 %s，品牌 %s，商品 %s，重登 %s，换号 %s（定时轮换 %s），"
        "登录失败 %s，跳过品牌 %s，续爬品牌 %s，错误 %s",
        STATS["categories"],
        STATS["brands"],
        STATS["products"],
        STATS["relogins"],
        STATS["account_switches"],
        STATS["scheduled_rotations"],
        STATS["login_failures"],
        STATS["skipped_brands"],
        STATS["resumed_brands"],
        STATS["errors"],
    )
    return STATS


def acquire_single_instance_lock():
    global SINGLE_INSTANCE_LOCK

    lock_path = Path(__file__).resolve().parent / "run" / "spider.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+", encoding="utf-8")

    try:
        handle.seek(0)
        handle.write("0")
        handle.flush()
        handle.seek(0)
        if msvcrt is not None:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        elif fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        logger.error(
            "另一个爬虫实例正在运行，当前进程退出。锁文件：%s",
            lock_path,
        )
        raise SystemExit(2)

    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    SINGLE_INSTANCE_LOCK = handle
    logger.info("单实例锁已获取：%s", lock_path)


def setup_file_logging():
    logs_dir = Path(__file__).resolve().parent / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(BEIJING_TZ).strftime("%Y%m%d_%H%M%S")
    log_path = logs_dir / f"crawl_{stamp}.log"
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%H:%M:%S",
    )
    formatter.converter = staticmethod(beijing_log_time)
    file_handler.setFormatter(formatter)
    logging.getLogger().addHandler(file_handler)
    logger.info("日志文件：%s", log_path)


def main():
    acquire_single_instance_lock()
    setup_file_logging()
    init_mongo()
    try:
        init_accounts()
        startup_ensure_data_access()
    except AuthExpired as exc:
        logger.error("没有可用的登录态：%s", exc)
        if HTTP_CLIENT is not None:
            HTTP_CLIENT.close()
        client.close()
        raise SystemExit(1)
    except Exception:
        logger.exception("账号池初始化失败")
        if HTTP_CLIENT is not None:
            HTTP_CLIENT.close()
        client.close()
        raise SystemExit(1)

    run_id = start_run()
    status = "success"
    error = None
    try:
        thread_products_all_data()
    except AuthExpired as exc:
        status = "failed"
        error = f"{type(exc).__name__}: {exc}"
        logger.error("任务因登录态/风控失败而停止：%s", exc)
    except Exception as exc:
        status = "failed"
        error = f"{type(exc).__name__}: {exc}"
        logger.exception("抓取任务失败")
    finally:
        finish_run(run_id, status, error)
        if HTTP_CLIENT is not None:
            HTTP_CLIENT.close()
        client.close()

    if status != "success":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
