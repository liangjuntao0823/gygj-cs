#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""整机迁移后统一替换数据库里的旧公网地址。

覆盖：
  - share_records.url（历史分享短链/H5）
  - app_config 表所有 JSON 值里的字符串（含在线更新 downloadURL）

默认预览；--apply 前自动做 SQLite 快照。

用法：
  python3 rewrite_origin_all.py --db /opt/meter-watch/house_v2.db \
    --old http://114.132.93.85 --new http://114.132.200.210
  python3 rewrite_origin_all.py ... --apply
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sqlite3
import sys
from datetime import datetime


def replace_strings(value, old: str, new: str):
    if isinstance(value, str):
        return value.replace(old, new)
    if isinstance(value, list):
        return [replace_strings(v, old, new) for v in value]
    if isinstance(value, dict):
        return {k: replace_strings(v, old, new) for k, v in value.items()}
    return value


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--old", required=True)
    parser.add_argument("--new", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    db_path = pathlib.Path(args.db)
    if not db_path.is_file():
        print(f"数据库不存在：{db_path}", file=sys.stderr)
        return 2
    old = args.old.rstrip("/")
    new = args.new.rstrip("/")
    if not old or not new or old == new:
        print("--old / --new 不合法", file=sys.stderr)
        return 2

    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    try:
        shares = db.execute(
            "SELECT id, room_key, url FROM share_records WHERE url LIKE ? ORDER BY id",
            (f"%{old}%",),
        ).fetchall()
        configs = []
        for row in db.execute("SELECT key, value FROM app_config ORDER BY key").fetchall():
            try:
                value = json.loads(row["value"] or "{}")
            except json.JSONDecodeError:
                continue
            after = replace_strings(value, old, new)
            if after != value:
                configs.append((row["key"], value, after))

        print(f"share_records 命中 {len(shares)} 条")
        for r in shares[:10]:
            print(f"  #{r['id']} {r['room_key']}\n    - {r['url']}\n    + {r['url'].replace(old, new)}")
        print(f"app_config 命中 {len(configs)} 个键：{[c[0] for c in configs]}")
        for key, before, after in configs:
            if key == "app":
                print(f"  update.downloadURL:\n    - {before.get('update', {}).get('downloadURL')}\n    + {after.get('update', {}).get('downloadURL')}")

        if not args.apply:
            print("预览模式：未写库。确认后加 --apply。")
            return 0
        if not shares and not configs:
            print("没有需要改的记录。")
            return 0

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = db_path.with_name(db_path.name + f".pre-origin-{stamp}")
        backup = sqlite3.connect(backup_path)
        try:
            db.backup(backup)
        finally:
            backup.close()
        print(f"已备份：{backup_path}")

        with db:
            for r in shares:
                db.execute("UPDATE share_records SET url=? WHERE id=?", (r["url"].replace(old, new), r["id"]))
            for key, _before, after in configs:
                db.execute("UPDATE app_config SET value=? WHERE key=?",
                           (json.dumps(after, ensure_ascii=False), key))
        left_shares = db.execute(
            "SELECT COUNT(*) FROM share_records WHERE url LIKE ?", (f"%{old}%",)
        ).fetchone()[0]
        left_cfg = 0
        for row in db.execute("SELECT value FROM app_config").fetchall():
            if old in (row["value"] or ""):
                left_cfg += 1
        print(f"已更新 share {len(shares)} 条、app_config {len(configs)} 个键；仍含旧地址 share={left_shares}, app_config={left_cfg}")
        return 0 if left_shares == 0 and left_cfg == 0 else 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
