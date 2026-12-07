# -*- coding: utf-8 -*-
r"""
从浏览器 DevTools 复制的 Cookie 字符串或整段 Request Headers 更新指定账号的 cookies 文件。

用法示例：
  1. 交互式粘贴（推荐，粘贴完按回车再按 Ctrl+Z 回车）：
     .\.venv\Scripts\python.exe scripts\update_cookie.py acc1
     .\.venv\Scripts\python.exe scripts\update_cookie.py acc2

  2. 直接传入 cookie 字符串：
     .\.venv\Scripts\python.exe scripts\update_cookie.py acc1 --cookie "vip_cps_cuid=...; PASSPORT_ACCESS_TOKEN=..."
"""

import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ACCOUNTS_FILE = ROOT / "config" / "vip_accounts.json"
STATE_FILE = ROOT / "config" / "vip_account_state.json"

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0"
)


def parse_input_block(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise ValueError("输入内容为空")

    cookie_line = None
    user_agent = DEFAULT_UA
    sec_ch_ua = None
    sec_ch_mobile = False
    sec_ch_platform = "Windows"

    # 支持单行纯 cookie 字符串，或 DevTools 复制的 key/value 多行请求头
    if len(lines) == 1 and "=" in lines[0] and ";" in lines[0]:
        raw = lines[0]
        if raw.lower().startswith("cookie:"):
            raw = raw.split(":", 1)[1].strip()
        cookie_line = raw
    else:
        idx = 0
        while idx < len(lines):
            line = lines[idx]
            lower = line.lower()
            if lower.startswith("cookie:"):
                cookie_line = line.split(":", 1)[1].strip()
                idx += 1
                continue
            if lower.startswith("user-agent:"):
                user_agent = line.split(":", 1)[1].strip()
                idx += 1
                continue
            if lower == "cookie" and idx + 1 < len(lines):
                cookie_line = lines[idx + 1]
                idx += 2
                continue
            if lower == "user-agent" and idx + 1 < len(lines):
                user_agent = lines[idx + 1]
                idx += 2
                continue
            if lower == "sec-ch-ua" and idx + 1 < len(lines):
                sec_ch_ua = lines[idx + 1]
                idx += 2
                continue
            if lower == "sec-ch-ua-mobile" and idx + 1 < len(lines):
                sec_ch_mobile = lines[idx + 1].strip() == "?1"
                idx += 2
                continue
            if lower == "sec-ch-ua-platform" and idx + 1 < len(lines):
                sec_ch_platform = lines[idx + 1].strip().strip('"')
                idx += 2
                continue
            if "PASSPORT_ACCESS_TOKEN=" in line or ("=" in line and ";" in line):
                cookie_line = line
            idx += 1

    if not cookie_line:
        raise ValueError("未能在输入中识别出 cookie 字段")

    cookies = []
    for part in cookie_line.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        cookies.append(
            {
                "name": name.strip(),
                "value": value.strip(),
                "domain": ".vip.com",
                "path": "/",
                "expires": -1,
            }
        )

    ua_data = None
    if sec_ch_ua:
        brands = []
        for brand, version in re.findall(r'"([^"]+)"\s*;\s*v="([^"]+)"', sec_ch_ua):
            brands.append({"brand": brand, "version": version})
        if brands:
            ua_data = {
                "brands": brands,
                "mobile": sec_ch_mobile,
                "platform": sec_ch_platform,
            }

    return cookies, user_agent, ua_data


def main():
    parser = argparse.ArgumentParser(description="更新指定唯品会账号的本地 cookies 文件")
    parser.add_argument("account", help="账号 ID（如 acc1、acc2）或手机号用户名")
    parser.add_argument("--cookie", help="直接传入 cookie 字符串（不传则从标准输入读取）")
    args = parser.parse_args()

    cfg = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
    target = None
    for item in cfg.get("accounts", []):
        if item.get("id") == args.account or item.get("username") == args.account:
            target = item
            break
    if not target:
        raise SystemExit(f"找不到账号：{args.account}")

    if args.cookie:
        raw_text = args.cookie
    else:
        print(
            f"请粘贴账号 {target['id']}（{target['username']}）的 Cookie 或整段 Request Headers，"
            "粘贴完成后按回车，再按 Ctrl+Z 并回车："
        )
        raw_text = sys.stdin.read()

    cookies, user_agent, ua_data = parse_input_block(raw_text)
    cookie_map = {c["name"]: c["value"] for c in cookies}
    out_path = (ROOT / target["cookie_file"]).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # 若新输入未包含 UA/Client Hints，沿用原有文件中的浏览器元数据
    if out_path.exists():
        try:
            old_payload = json.loads(out_path.read_text(encoding="utf-8"))
            if isinstance(old_payload, dict):
                if ua_data is None and old_payload.get("user_agent_data"):
                    ua_data = old_payload["user_agent_data"]
                if user_agent == DEFAULT_UA and old_payload.get("user_agent"):
                    user_agent = old_payload["user_agent"]
        except Exception:
            pass

    payload = {
        "saved_at": time.time(),
        "account_id": target["id"],
        "source": "manual_cookie_header",
        "user_agent": user_agent,
        "user_agent_data": ua_data,
        "cookies": cookies,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 同步解除该账号在 vip_account_state.json 中的冷却状态
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            risk_list = state.get("risk_list") or []
            if target["id"] in risk_list:
                risk_list.remove(target["id"])
            acc_entry = (state.setdefault("accounts", {})).setdefault(target["id"], {})
            acc_entry["blocked_until"] = 0
            acc_entry["last_error"] = None
            STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    print(
        f"已更新 {target['id']}（{target['username']}）：共 {len(cookies)} 个 cookie -> {out_path}\n"
        f"  VipRUID={cookie_map.get('VipRUID')}, PASSPORT_ACCESS_TOKEN={'已包含' if 'PASSPORT_ACCESS_TOKEN' in cookie_map else '缺失!'}"
    )


if __name__ == "__main__":
    main()
