#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把指定 IPA 挂成在线更新最新版，并只保留这一个安装包。

用法（新机）：
  python3 set_release.py --db /opt/meter-watch/house_v2.db \
    --ipa /home/ubuntu/公寓管家1.0-b69.ipa \
    --origin http://114.132.200.210:8082 \
    --version 1.0 --build 69 \
    --notes "设置页支持已连接状态保存新服务器地址，保留授权令牌，不重新接入"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import shutil
import sqlite3
import sys
from datetime import datetime, timezone, timedelta
from urllib.parse import quote


def sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--ipa", required=True)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--version", default="1.0")
    parser.add_argument("--build", type=int, required=True)
    parser.add_argument("--notes", default="")
    parser.add_argument("--no-changelog", action="store_true", help="测试构建不写入版本更新记录")
    args = parser.parse_args()

    db_path = pathlib.Path(args.db)
    ipa = pathlib.Path(args.ipa)
    origin = args.origin.rstrip("/")
    if not db_path.is_file() or not ipa.is_file():
        print("数据库或 IPA 不存在", file=sys.stderr)
        return 2

    releases = db_path.parent / "media_v2" / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    target = releases / ipa.name
    if ipa.resolve() != target.resolve():
        shutil.copy2(ipa, target)
    for old in releases.rglob("*.ipa"):
        if old.resolve() != target.resolve():
            old.unlink()
            print(f"移除旧包：{old.name}")

    size = target.stat().st_size
    digest = sha256(target)
    now = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    download = f"{origin}/api/public/release/{quote(target.name)}"

    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    try:
        row = db.execute("SELECT value FROM app_config WHERE key='app'").fetchone()
        if not row:
            print("app_config 缺少 app 键", file=sys.stderr)
            return 2
        cfg = json.loads(row["value"] or "{}")
        cfg["updatedAt"] = now
        cfg["updatedBy"] = "migration"
        cfg["update"] = {
            "latestVersion": args.version,
            "latestBuild": args.build,
            "releasedAt": now,
            "sizeBytes": size,
            "sha256": digest,
            "objectKey": f"releases/{target.name}",
            "downloadURL": download,
            "notes": [args.notes] if args.notes else [],
        }
        if not args.no_changelog:
            changelog = cfg.get("changelog")
            if not isinstance(changelog, list):
                changelog = []
            changelog = [x for x in changelog if not (isinstance(x, dict) and x.get("version") == f"v{args.version}-b{args.build}")]
            changelog.insert(0, {
                "version": f"v{args.version}-b{args.build}",
                "date": now[:10],
                "changes": [args.notes] if args.notes else [],
            })
            cfg["changelog"] = changelog

        backup = db_path.with_name(db_path.name + f".pre-release-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
        dst = sqlite3.connect(backup)
        try:
            db.backup(dst)
        finally:
            dst.close()
        print(f"已备份：{backup}")

        with db:
            db.execute("UPDATE app_config SET value=? WHERE key='app'",
                       (json.dumps(cfg, ensure_ascii=False),))
        print(json.dumps(cfg["update"], ensure_ascii=False, indent=2))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
