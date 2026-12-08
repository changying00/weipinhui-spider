# -*- coding: utf-8 -*-
"""环境自检：浏览器反检测关键值 + TLS/代理出口。

不会访问唯品会，不会登录。只打开 about:blank 和公共检测页。

示例：
    python scripts/check_env.py --account acc1
    python scripts/check_env.py --account acc1 --no-browser
    python scripts/check_env.py --account acc1 --no-tls
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from playwright.async_api import async_playwright  # noqa: E402

from vip_http import HTTPClient  # noqa: E402
from vip_stealth import (  # noqa: E402
    launch_account_context,
    log_stealth_state,
    release_profile_lock,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("check-env")


def load_account(account_id: str) -> dict:
    path = ROOT / "config" / "vip_accounts.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"读取账号配置失败：{path}（{exc}）")
    accounts = data.get("accounts") if isinstance(data, dict) else data
    for item in accounts or []:
        if isinstance(item, dict) and item.get("id") == account_id:
            return item
    raise SystemExit(f"账号配置里找不到 id={account_id}")


async def check_browser(account: dict) -> None:
    playwright = await async_playwright().start()
    context = None
    lock = None
    try:
        context, lock = await launch_account_context(playwright, account)
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto("about:blank")
        state = await log_stealth_state(page)
        print(json.dumps(state, ensure_ascii=False, indent=2))

        webdriver = state.get("webdriver")
        if webdriver not in (False, None):
            logger.error(
                "navigator.webdriver=%r，仍会被识别为自动化；"
                "请确认使用的是本机 Chrome 且参数未被覆盖",
                webdriver,
            )
        if state.get("pluginsIsArray"):
            logger.warning("navigator.plugins 是普通数组（不是 PluginArray），这是伪造痕迹")
        if not state.get("chromeObject"):
            logger.warning("window.chrome 不存在，可能不是真实 Chrome（about:blank 下 runtime 为空是正常的）")
    finally:
        if context is not None:
            await context.close()
        release_profile_lock(lock)
        await playwright.stop()


def check_http(account: dict) -> None:
    client = HTTPClient(account)
    try:
        print(f"HTTP 后端：{client.backend}，代理：{client.proxy or '无'}")
        for url in (
            "https://tls.browserleaks.com/json",
            "https://ipinfo.io/json",
        ):
            try:
                response = client.get(url, timeout=20)
                print(f"\n{url} -> HTTP {response.status_code}")
                print((response.text or "")[:800])
            except Exception as exc:
                logger.warning("%s 请求失败：%s", url, exc)
    finally:
        client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="浏览器/TLS/代理环境自检")
    parser.add_argument("--account", default="acc1", help="账号 id（读取其 profile/proxy）")
    parser.add_argument("--no-browser", action="store_true", help="跳过浏览器检查")
    parser.add_argument("--no-tls", action="store_true", help="跳过 TLS/代理检查")
    args = parser.parse_args()

    account = load_account(args.account)
    logger.info("检查账号：%s", account.get("id"))

    if not args.no_browser:
        asyncio.run(check_browser(account))
    if not args.no_tls:
        check_http(account)

    logger.info("自检完成。注意：自检结果只代表环境，不代表唯品会一定不风控。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
