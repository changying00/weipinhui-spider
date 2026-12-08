# -*- coding: utf-8 -*-
"""人工解除账号的 TFS/人工处理状态。

用途：确认账号已经解封（或换了新账号）后，把 ``block_kind`` 清掉，
否则主爬虫会一直拒绝自动登录该账号。

示例：
    python scripts/clear_account_risk.py --list
    python scripts/clear_account_risk.py --account acc1
    python scripts/clear_account_risk.py --all
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE_FILE = Path(
    os.getenv(
        "VIP_ACCOUNT_STATE_FILE",
        str(ROOT / "config" / "vip_account_state.json"),
    )
).expanduser().resolve()


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"accounts": {}, "risk_list": []}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"读取状态文件失败：{STATE_FILE}（{exc}）")
    if not isinstance(data, dict):
        raise SystemExit(f"状态文件格式不正确：{STATE_FILE}")
    data.setdefault("accounts", {})
    data.setdefault("risk_list", [])
    return data


def save_state(data: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temporary, STATE_FILE)


def describe(account_id: str, entry: dict) -> str:
    blocked_until = float(entry.get("blocked_until") or 0)
    remaining = max(0, int(blocked_until - time.time()))
    return (
        f"{account_id}: kind={entry.get('block_kind') or '-'} "
        f"reason={entry.get('block_reason') or entry.get('last_error') or '-'} "
        f"remaining={remaining}s "
        f"last_login={(entry.get('last_login_result') or {}).get('status') or '-'}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="人工清除账号 TFS/人工处理状态")
    parser.add_argument("--account", action="append", default=[], help="账号 id，可重复")
    parser.add_argument("--all", action="store_true", help="清除全部账号")
    parser.add_argument("--list", action="store_true", help="只查看状态")
    args = parser.parse_args()

    data = load_state()
    accounts = data.get("accounts") or {}

    if args.list or (not args.account and not args.all):
        if not accounts:
            print("状态文件中没有账号记录")
        for account_id, entry in accounts.items():
            print(describe(account_id, entry if isinstance(entry, dict) else {}))
        if not args.list and not args.account and not args.all:
            print("\n使用 --account acc1 或 --all 清除状态")
        return 0

    targets = list(accounts.keys()) if args.all else args.account
    cleared = []
    for account_id in targets:
        entry = accounts.setdefault(account_id, {})
        entry["blocked_until"] = 0
        entry["block_kind"] = None
        entry["block_reason"] = None
        entry["last_error"] = None
        risk_list = data.setdefault("risk_list", [])
        if account_id in risk_list:
            risk_list.remove(account_id)
        cleared.append(account_id)

    save_state(data)
    print("已清除：", ", ".join(cleared) if cleared else "（无匹配账号）")
    print("注意：这只清除本地状态，不代表唯品会已经解封；建议先手动登录验证。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
