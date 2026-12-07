# -*- coding: utf-8 -*-
"""
把 vip_shop 里已有的时间字段从 UTC 墙上时间迁移到北京时间（+8 小时）。

只处理本项目使用的字段，并在 migration_meta 里写标记；重复运行不会重复加 8 小时。
"""

import os
from datetime import datetime, timedelta, timezone

from pymongo import MongoClient


MONGO_URI = os.getenv(
    "MONGO_URI",
    "mongodb://root:123456@127.0.0.1:27017/?authSource=admin",
)
MONGO_DB = os.getenv("MONGO_DB", "vip_shop")
MIGRATION_ID = "beijing_time_shift_8h"
BEIJING_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")

FIELDS_BY_COLLECTION = {
    "products": ("created_at", "updated_at"),
    "categories": ("created_at", "updated_at"),
    "brands": ("created_at", "updated_at"),
    "scrape_runs": ("started_at", "finished_at"),
    "crawl_progress": ("created_at", "updated_at"),
}


def add_eight_hours(expression):
    return {
        "$cond": [
            {"$eq": [{"$type": expression}, "date"]},
            {
                "$dateAdd": {
                    "startDate": expression,
                    "unit": "hour",
                    "amount": 8,
                }
            },
            expression,
        ]
    }


def main():
    client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
    db = client[MONGO_DB]
    meta = db["migration_meta"]

    if meta.find_one({"_id": MIGRATION_ID}):
        print("already migrated:", MIGRATION_ID)
        client.close()
        return

    print("database:", MONGO_DB)
    total_modified = 0
    for collection_name, fields in FIELDS_BY_COLLECTION.items():
        collection = db[collection_name]
        set_stage = {
            field: add_eight_hours(f"${field}") for field in fields
        }
        set_stage["beijing_time_shifted"] = True
        if collection_name in {"scrape_runs", "crawl_progress"}:
            set_stage["timezone"] = "Asia/Shanghai"

        result = collection.update_many(
            {"beijing_time_shifted": {"$ne": True}},
            [{"$set": set_stage}],
        )
        total_modified += result.modified_count
        print(
            f"{collection_name}: matched={result.matched_count}, "
            f"modified={result.modified_count}"
        )

    meta.update_one(
        {"_id": MIGRATION_ID},
        {
            "$set": {
                "applied_at": datetime.now(BEIJING_TZ).replace(tzinfo=None),
                "hours": 8,
                "timezone": "Asia/Shanghai",
            }
        },
        upsert=True,
    )
    print("migration complete, modified:", total_modified)
    client.close()


if __name__ == "__main__":
    main()
