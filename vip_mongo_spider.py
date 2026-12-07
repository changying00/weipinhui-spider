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

启动与降级：
    启动时按顺序验证账号能否真正取到数据：现有 cookies -> 不行则自动登录拿新
    cookies 再验证 -> 还不行换下一个账号；全部失败则停止运行。
    所有账号都在冷却中时，不会干等，而是逐个强制重新登录取新 cookies 再验证；
    重新登录后仍被 TFS 风控的账号冷却 1 小时（VIP_TFS_RELOGIN_BLOCK_SECONDS），
    全部仍不行才进入最长 70 分钟的等待（VIP_ACCOUNT_MAX_WAIT_SECONDS）。
    运行中被 TFS 风控：自动换下一个账号的 cookies 取数，cookies 过期则自动登录，
    新 cookies 仍不可用继续换号。默认每 30 分钟轮换账号（VIP_ACCOUNT_ROTATE_SECONDS）。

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
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from pymongo import ASCENDING, MongoClient, UpdateOne
from pymongo.errors import BulkWriteError, PyMongoError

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

headers = {
    "accept": "*/*",
    "accept-language": "zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6",
    "referer": "https://list.vip.com/",
    "sec-ch-ua": '"Chromium";v="158", "Not.A/Brand";v="24", "Microsoft Edge";v="158"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "script",
    "sec-fetch-mode": "no-cors",
    "sec-fetch-site": "same-site",
    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0",
}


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
ACCOUNT_ROTATE_SECONDS = int(
    os.getenv("VIP_ACCOUNT_ROTATE_SECONDS", "1800")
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
# 重新登录拿到新 cookies 后仍然被 TFS 风控：账号冷却 1 小时
TFS_RELOGIN_BLOCK_SECONDS = int(
    os.getenv("VIP_TFS_RELOGIN_BLOCK_SECONDS", "3600")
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
MIN_REQUEST_INTERVAL = float(os.getenv("VIP_MIN_REQUEST_INTERVAL", "2.0"))
MAX_REQUEST_INTERVAL = float(os.getenv("VIP_MAX_REQUEST_INTERVAL", "4.0"))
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
AUTH_COOKIE_NAMES = {
    "PASSPORT_ACCESS_TOKEN",
    "VipUID",
    "VipRUID",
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
    global LAST_REQUEST_AT
    if MAX_REQUEST_INTERVAL <= 0:
        return
    target_interval = random.uniform(
        MIN_REQUEST_INTERVAL,
        max(MIN_REQUEST_INTERVAL, MAX_REQUEST_INTERVAL),
    )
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


def apply_browser_metadata(payload):
    """让 requests 的 UA / Client Hints 与登录浏览器保持一致。"""
    user_agent = payload.get("user_agent")
    if user_agent:
        headers["user-agent"] = str(user_agent)

    user_agent_data = payload.get("user_agent_data")
    if isinstance(user_agent_data, dict):
        brands = user_agent_data.get("brands")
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

        platform = user_agent_data.get("platform")
        if platform:
            headers["sec-ch-ua-platform"] = f'"{platform}"'

        mobile = user_agent_data.get("mobile")
        if mobile is not None:
            headers["sec-ch-ua-mobile"] = "?1" if mobile else "?0"

    if user_agent or user_agent_data:
        logger.info("已同步登录浏览器的 User-Agent / Client Hints")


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
    apply_browser_metadata(payload)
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
        state_accounts[account["id"]] = {
            "login_history": history[-10:],
            "blocked_until": float(entry.get("blocked_until") or 0),
            "last_error": entry.get("last_error"),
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
            "last_error": None,
        },
    )


def is_account_available(account):
    if not account or not account.get("enabled", True):
        return False
    if account["id"] in ACCOUNT_STATE.get("risk_list", []):
        return False
    entry = get_account_state(account["id"])
    return float(entry.get("blocked_until") or 0) <= time.time()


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
    now = time.time()
    risk_list = ACCOUNT_STATE.setdefault("risk_list", [])
    changed = False
    for account in ACCOUNTS:
        entry = get_account_state(account["id"])
        blocked_until = float(entry.get("blocked_until") or 0)
        if blocked_until and blocked_until <= now:
            entry["blocked_until"] = 0
            entry["last_error"] = None
            if account["id"] in risk_list:
                risk_list.remove(account["id"])
            changed = True
    if changed:
        save_account_state()
    return changed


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
    """所有账号都不可用时：逐个强制重新登录取新 cookies，而不是干等。

    每个账号：
      1. 强制重新登录（跳过登录冷却）；
      2. 用新 cookies 真正取一次数据验证；
      3. 仍被 TFS 风控 -> 该账号冷却 1 小时，换下一个；
         登录失败/其他验证失败 -> 冷却 LOGIN_FAILURE_BLOCK_SECONDS 后换下一个。
    任一账号验证通过即返回该账号；全部失败返回 None。
    """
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


def record_login_result(account_id, success, error=None):
    entry = get_account_state(account_id)
    history = entry.setdefault("login_history", [])
    history.append(
        {
            "success": bool(success),
            "at": time.time(),
            "error": error,
        }
    )
    entry["login_history"] = history[-10:]
    entry["last_error"] = None if success else error
    if success:
        entry["blocked_until"] = 0
        risk_list = ACCOUNT_STATE.setdefault("risk_list", [])
        if account_id in risk_list:
            risk_list.remove(account_id)
    save_account_state()


def recent_login_failures(account_id):
    history = get_account_state(account_id).get("login_history") or []
    recent = history[-LOGIN_FAILURE_WINDOW:]
    return sum(1 for item in recent if not item.get("success"))


def should_switch_account(account_id):
    return recent_login_failures(account_id) >= LOGIN_FAILURE_LIMIT


def block_account(account_id, seconds, reason):
    entry = get_account_state(account_id)
    entry["blocked_until"] = time.time() + max(0, seconds)
    entry["last_error"] = reason
    risk_list = ACCOUNT_STATE.setdefault("risk_list", [])
    if account_id not in risk_list:
        risk_list.append(account_id)
    save_account_state()


def unblock_account(account_id):
    entry = get_account_state(account_id)
    entry["blocked_until"] = 0
    entry["last_error"] = None
    risk_list = ACCOUNT_STATE.setdefault("risk_list", [])
    if account_id in risk_list:
        risk_list.remove(account_id)
    save_account_state()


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
            # 全部账号在冷却中：先逐个强制重新登录拿新 cookies，而不是干等
            logger.warning(
                "启动时全部账号暂不可用，逐个尝试重新登录刷新 cookies……"
            )
            replacement = relogin_all_unavailable("启动时全部账号不可用")
        if not replacement:
            # 重登后仍全部被风控：等待最早解封的账号（最长 70 分钟）
            replacement = wait_for_available_account(
                "重新登录后全部账号仍被风控"
            )
        if not replacement:
            raise RuntimeError("三个账号都不可用，等待后仍没有恢复")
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


def login_account(account, reason, force=False):
    if not AUTO_LOGIN:
        logger.error("账号 %s 需要登录，但 AUTO_LOGIN=False", account["id"])
        return False
    if not LOGIN_SCRIPT.exists():
        logger.error("找不到登录脚本：%s", LOGIN_SCRIPT)
        return False

    account_id = account["id"]
    now = time.time()
    last_attempt = LOGIN_ATTEMPTS.get(account_id, 0.0)
    if not force and now - last_attempt < LOGIN_COOLDOWN:
        logger.error(
            "账号 %s 距离上次登录不到 %s 秒，暂不重复打开浏览器",
            account_id,
            LOGIN_COOLDOWN,
        )
        return False
    LOGIN_ATTEMPTS[account_id] = now

    set_active_account(account_id)
    login_started_at = now - 1.0
    logger.warning(
        "账号 %s（%s）开始登录，原因：%s",
        account_id,
        account["username"],
        reason,
    )

    login_env = os.environ.copy()
    login_env["VIP_USERNAME"] = account["username"]
    login_env["VIP_PASSWORD"] = account["password"]
    login_env["VIP_ACCOUNT_ID"] = account_id
    login_env["VIP_COOKIE_FILE"] = str(COOKIE_FILE)
    login_env["VIP_STORAGE_FILE"] = str(
        COOKIE_FILE.with_name(
            f"vip_storage_state_{account_id}.json"
        )
    )

    try:
        result = subprocess.run(
            [sys.executable, str(LOGIN_SCRIPT)],
            cwd=str(LOGIN_SCRIPT.parent),
            env=login_env,
            timeout=LOGIN_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        message = f"登录脚本超过 {LOGIN_TIMEOUT} 秒"
        logger.error("账号 %s %s", account_id, message)
        record_login_result(account_id, False, message)
        STATS["login_failures"] += 1
        return False
    except OSError as exc:
        message = f"启动登录脚本失败：{exc}"
        logger.error("账号 %s %s", account_id, message)
        record_login_result(account_id, False, message)
        STATS["login_failures"] += 1
        return False

    if result.returncode != 0:
        message = f"登录脚本退出码 {result.returncode}"
        logger.error("账号 %s %s", account_id, message)
        record_login_result(account_id, False, message)
        STATS["login_failures"] += 1
        return False
    if not load_cookies_from_file(min_saved_at=login_started_at):
        message = "登录脚本结束但没有生成新 cookies"
        logger.error("账号 %s %s", account_id, message)
        record_login_result(account_id, False, message)
        STATS["login_failures"] += 1
        return False

    record_login_result(account_id, True)
    STATS["relogins"] += 1
    logger.info("账号 %s 登录成功，cookies 已刷新", account_id)
    return True


def ensure_cookies():
    account = get_active_account()
    if not account:
        raise AuthExpired("账号池没有可用账号")
    set_active_account(account["id"], persist=False)

    if load_cookies_from_file():
        return

    if AUTO_LOGIN and login_account(account, "启动时没有可用 cookies"):
        return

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

    raise AuthExpired("启用账号都没有可用的 cookies，启动失败")


def startup_ensure_data_access():
    """启动时逐个账号验证“能真正取到数据”，全部失败则停止程序。

    流程：
      1. 从上次使用的账号开始，按顺序尝试全部启用账号；
      2. 有 cookies 就先用现有 cookies 取一次数据：
           - 成功 -> 启动完成
           - 被 TFS 风控 -> 换下一个账号的 cookies
           - cookies 过期/异常 -> 自动登录本账号拿新 cookies 再验证
      3. 新 cookies 仍然取不到数据 -> 换下一个账号；
      4. 所有账号都不行 -> 抛 AuthExpired，主程序停止运行。
    """
    order = enabled_accounts_from_active()
    if not order:
        raise AuthExpired("账号池没有可用账号")

    for account in order:
        account_id = account["id"]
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
                logger.warning(
                    "账号 %s 现有 cookies 被 TFS 风控，换下一个账号", account_id
                )
                block_account(
                    account_id,
                    RISK_BLOCK_SECONDS,
                    "启动验证被 TFS 风控",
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
            logger.warning("账号 %s 自动登录失败，换下一个账号", account_id)
            block_account(
                account_id,
                LOGIN_FAILURE_BLOCK_SECONDS,
                "启动验证时自动登录失败",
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
            # 重新登录后仍然是风控：这个号冷却 1 小时
            block_account(
                account_id,
                TFS_RELOGIN_BLOCK_SECONDS,
                "重新登录后仍被 TFS 风控，冷却 1 小时",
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
        return recover_from_tfs(account, reason)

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
    return str(
        cookies.get("VipRUID")
        or cookies.get("vip_sec_fp_vid")
        or "684059340"
    )


def current_mars_cid():
    return str(
        cookies.get("mars_cid")
        or "1796263566266_1a26a49f7df08771e09c876e665ac919"
    )


def current_tfs_token():
    return str(
        cookies.get("tfs_fp_token")
        or cookies.get("vip_sec_fp_wtk")
        or ""
    )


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
        token = current_tfs_token()
        if token:
            synced["tfs_fp_token"] = token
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
    if "_" in synced:
        synced["_"] = str(int(time.time() * 1000))
    return synced


def _request_json_once(url, params, retries=3):
    last_error = None
    for attempt in range(1, retries + 1):
        pace_request()
        req_params = sync_request_params(params)
        try:
            response = requests.get(
                url,
                params=req_params,
                cookies=cookies,
                headers=headers,
                timeout=20,
            )
        except requests.RequestException as exc:
            last_error = exc
            logger.warning("请求失败（%s/%s）：%s", attempt, retries, exc)
            if attempt < retries:
                time.sleep(random.uniform(1.5, 3.0))
            continue

        text = response.text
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
            if looks_like_auth_failure(response, text):
                raise AuthFailure(
                    "接口返回登录/风控页面",
                    is_tfs=(
                        response.status_code == 920
                        or "forbidden by tfs" in text.lower()
                    ),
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
            if is_tfs_block(data):
                reason = "TFS 风控拦截（code 11000）"
            elif isinstance(data, dict) and data.get("msg"):
                reason = f"接口提示：{data.get('msg')}"
            else:
                reason = "接口提示登录失效/被风控"
            raise AuthFailure(
                reason,
                is_tfs=(
                    response.status_code == 920
                    or is_tfs_block(data)
                ),
            )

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
    maybe_rotate_account()
    recoveries = 0
    enabled_count = sum(1 for item in ACCOUNTS if item.get("enabled", True))
    max_recoveries = max(1, (enabled_count or len(ACCOUNTS)) + 2) if ACCOUNTS else 3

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
        "user_id": "684059340",
        "mars_cid": "1796263566266_1a26a49f7df08771e09c876e665ac919",
        "wap_consumer": "b",
        "is_default_area": "1",
        "hierarchyId": CATEGORY_HIERARCHY_ID,
        "categoryId": CATEGORY_ROOT_ID,
        "clientFrom": "PC",
        "net": "wifi",
        "width": "1707",
        "height": "960",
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
        "user_id": "684059340",
        "mars_cid": "1796263566266_1a26a49f7df08771e09c876e665ac919",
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
        "tfs_fp_token": "cwEAAzVqMTlGQH3wbOLn9BspFJQPoykVa1EXnDDlMypRUMVE60U9is9KjzLvRzgEtTUKQhAH8g_sR_flL88S68ISgiXhqsc",
    }


def get_goods_count(brand_id, rule_id):
    params = base_rule_params(rule_id)
    params.update(
        {
            "uid": "684059340",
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
            "uid": "684059340",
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
        "user_id": "684059340",
        "mars_cid": "1796263566266_1a26a49f7df08771e09c876e665ac919",
        "wap_consumer": "b",
        "is_default_area": "1",
        "productIds": "",
        "scene": "rule_stream",
        "standby_id": "nature",
        "extParams": '{"stdSizeVids":"","preheatTipsVer":"3","couponVer":"v2","exclusivePrice":"1","iconSpec":"2x","ic2label":1,"superHot":1,"bigBrand":"1"}',
        "context": '{"615":"1","872":"1"}',
        "tfs_fp_token": "cwEAAzVqMTlGQH3wbOLn9BspFJQPoykVa1EXnDDlMypRUMVE60U9is9KjzLvRzgEtTUKQhAH8g_sR_flL88S68ISgiXhqsc",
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

        time.sleep(random.uniform(1.0, 2.0))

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
        "user_id": "684059340",
        "mars_cid": "1796263566266_1a26a49f7df08771e09c876e665ac919",
        "wap_consumer": "b",
        "is_default_area": "1",
        "mtmsRuleId": str(category_id),
        "fields": "brandStore,category,props,vipService",
        "categoryId": "",
        "brandStoreSns": "",
        "salePlatform": "1",
        "tfs_fp_token": "cwEAAzVqMa9zs8qj4kYmsw-_O10hyb-LZ3Vpfh3OYxGpf1hm5zNFWiG9eOq6nNR95EOMqaLLDLqFGULqIrSANqI5Eq4zWkw",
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
        time.sleep(random.uniform(0.8, 1.5))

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
                        time.sleep(random.uniform(0.5, 1.0))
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

        time.sleep(random.uniform(0.5, 1.0))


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
        "user_id": "642075436",
        "mars_cid": "1796263566266_1a26a49f7df08771e09c876e665ac919",
        "wap_consumer": "b",
        "is_default_area": "1",
        "hierarchyId": CATEGORY_HIERARCHY_ID,
        "categoryId": CATEGORY_ROOT_ID,
        "clientFrom": "PC",
        "net": "wifi",
        "width": "1707",
        "height": "960",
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
        try:
            all_brand_content(category)
        except AuthExpired:
            raise
        except Exception:
            STATS["errors"] += 1
            logger.exception("分类抓取失败：%s", category_path)
        time.sleep(random.uniform(0.5, 1.0))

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
        client.close()
        raise SystemExit(1)
    except Exception:
        logger.exception("账号池初始化失败")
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
        client.close()

    if status != "success":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
