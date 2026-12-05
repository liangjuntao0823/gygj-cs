#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 share_records.url 里的旧公网地址替换成新地址。

默认只预览，不写库；确认后加 --apply。
执行前自动做一份 SQLite 快照到同目录：house_v2.db.pre-origin-<时间>。

用法：
  python3 rewrite_share_origin.py \
    --db /opt/meter-watch/house_v2.db \
    --old http://114.132.93.85 \
    --new http://NEW_HOST
  # 确认预览数量后
  python3 rewrite_share_origin.py ... --apply
"""

from __future__ import annotations

import argparse
import pathlib
import sqlite3
import sys
from datetime import datetime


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
    if not old or not new:
        print("--old / --new 不能为空", file=sys.stderr)
        return 2
    if old == new:
        print("新旧地址相同，无需处理", file=sys.stderr)
        return 2

    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT id, room_key, url FROM share_records WHERE url LIKE ? ORDER BY id",
            (f"%{old}%",),
        ).fetchall()
        print(f"命中 {len(rows)} 条 share_records.url 含旧地址 {old}")
        for r in rows[:10]:
            before = r["url"]
            after = before.replace(old, new)
            print(f"  #{r['id']} {r['room_key']}\n    - {before}\n    + {after}")
        if len(rows) > 10:
            print(f"  ... 其余 {len(rows) - 10} 条略")

        if not args.apply:
            print("预览模式：未写库。确认后加 --apply。")
            return 0
        if not rows:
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
            changed = 0
            for r in rows:
                after = r["url"].replace(old, new)
                if after != r["url"]:
                    db.execute("UPDATE share_records SET url=? WHERE id=?", (after, r["id"]))
                    changed += 1
        left = db.execute(
            "SELECT COUNT(*) FROM share_records WHERE url LIKE ?", (f"%{old}%",)
        ).fetchone()[0]
        print(f"已更新 {changed} 条；仍含旧地址 {left} 条")
        return 0 if left == 0 else 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
