#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公寓管家服务器迁移逐项验收。

在新服务器安装完成后执行：
  python3 verify_migration.py \
    --db /opt/meter-watch/house_v2.db \
    --media /opt/meter-watch/media_v2 \
    --manifest /home/ubuntu/gygj-migration-20261201/manifest.json \
    --base-url http://127.0.0.1:8082 \
    --public-origin http://NEW_HOST:8082

退出码 0 表示全部硬性检查通过；非 0 表示有阻断项。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import sqlite3
import stat
import sys
import urllib.error
import urllib.request
from typing import Any

OK = "PASS"
WARN = "WARN"
FAIL = "FAIL"

results: list[tuple[str, str, str]] = []


def add(level: str, name: str, detail: str) -> None:
    results.append((level, name, detail))
    print(f"[{level}] {name}: {detail}")


def require(level: str, name: str, detail: str) -> None:
    add(level, name, detail)
    if level == FAIL:
        raise SystemExit(1)


def sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def db_one(db: sqlite3.Connection, sql: str, default: int = 0) -> int:
    try:
        row = db.execute(sql).fetchone()
        return int(row[0]) if row and row[0] is not None else default
    except (sqlite3.Error, TypeError, ValueError):
        return default


def http_json(url: str, timeout: float = 5.0) -> tuple[int, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw.decode("utf-8"))
            except Exception:
                return resp.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, str(e)


def media_path(media_root: pathlib.Path, object_key: str) -> pathlib.Path | None:
    key = object_key.strip().lstrip("/")
    candidates = [key]
    # 老数据可能写 h/ 前缀；b65 已确认生产当前全是 houses/，保留兼容。
    if key.startswith("h/"):
        candidates.append("houses/" + key[2:])
    for c in candidates:
        p = media_root / c
        if p.is_file():
            return p
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--media", required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:8082")
    parser.add_argument("--public-origin", default="")
    parser.add_argument("--strict-extra-media", action="store_true",
                        help="houses/ 下出现未登记文件时判失败；默认只告警")
    parser.add_argument("--skip-http", action="store_true",
                        help="只校验 DB/媒体/配置，不请求 HTTP；用于离线验收")
    args = parser.parse_args()

    db_path = pathlib.Path(args.db)
    media_root = pathlib.Path(args.media)
    manifest_path = pathlib.Path(args.manifest)

    require(OK if db_path.is_file() else FAIL, "DB 文件", str(db_path))
    require(OK if media_root.is_dir() else FAIL, "媒体目录", str(media_root))
    require(OK if manifest_path.is_file() else FAIL, "manifest", str(manifest_path))

    manifest = json.loads(manifest_path.read_text("utf-8"))
    expected = manifest.get("counts", {})

    # 1) SQLite 完整性
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
    require(OK if integrity == "ok" else FAIL, "SQLite integrity_check", str(integrity))

    counts = {
        "houses": db_one(db, "SELECT COUNT(*) FROM houses WHERE is_deleted=0"),
        "tower1": db_one(db, "SELECT COUNT(*) FROM houses WHERE is_deleted=0 AND tower=1"),
        "tower2": db_one(db, "SELECT COUNT(*) FROM houses WHERE is_deleted=0 AND tower=2"),
        "media_refs": db_one(db, "SELECT COUNT(*) FROM media_refs"),
        "media_hashes": db_one(db, "SELECT COUNT(*) FROM media_hashes"),
        "ledger_events": db_one(db, "SELECT COUNT(*) FROM ledger_events"),
        "share_records": db_one(db, "SELECT COUNT(*) FROM share_records"),
        "outbox_pending": db_one(db, "SELECT COUNT(*) FROM outbox WHERE status='pending'"),
        "outbox_total": db_one(db, "SELECT COUNT(*) FROM outbox"),
    }

    for key, got in counts.items():
        want = expected.get(key)
        if want is None:
            add(WARN, f"DB 计数 {key}", f"manifest 未提供，当前 {got}")
        elif int(want) == got:
            add(OK, f"DB 计数 {key}", str(got))
        else:
            add(FAIL, f"DB 计数 {key}", f"manifest={want}，当前={got}")

    if counts["outbox_pending"]:
        add(WARN, "待发 outbox", f"{counts['outbox_pending']} 条 pending；割接前应尽量清空")
    else:
        add(OK, "待发 outbox", "0 条 pending")

    # 2) share_secret
    secret = db_path.parent / "share_secret"
    if not secret.is_file():
        add(FAIL, "share_secret", "缺失；历史分享链接会全部失效")
    else:
        data = secret.read_bytes()
        mode = stat.S_IMODE(secret.stat().st_mode)
        add(OK if len(data) >= 16 else FAIL, "share_secret 长度", f"{len(data)}B")
        add(OK if mode == 0o600 else WARN, "share_secret 权限", oct(mode))

    # 3) 配置文件可解析
    for name in ["service.json", "tenants.json", "state.json", "notify.json", "admin.json"]:
        p = db_path.parent / name
        if not p.is_file():
            add(FAIL, f"配置 {name}", "缺失")
            continue
        try:
            json.loads(p.read_text("utf-8"))
            add(OK, f"配置 {name}", f"{p.stat().st_size}B JSON 可解析")
        except Exception as e:
            add(FAIL, f"配置 {name}", f"JSON 解析失败：{e}")

    env_path = db_path.parent / ".env"
    if args.public_origin:
        env_text = env_path.read_text("utf-8", "replace") if env_path.is_file() else ""
        hit = [line for line in env_text.splitlines()
               if line.strip().startswith("HOUSE_PUBLIC_ORIGIN=")]
        want = args.public_origin.rstrip("/")
        if not hit:
            add(FAIL, "HOUSE_PUBLIC_ORIGIN", "未配置；新生成的分享链接会写错 Host")
        elif hit[-1].split("=", 1)[1].strip().rstrip("/") == want:
            add(OK, "HOUSE_PUBLIC_ORIGIN", want)
        else:
            add(FAIL, "HOUSE_PUBLIC_ORIGIN", f"期望 {want}，实际 {hit[-1]}")

    # 4) 媒体引用逐条存在、大小/哈希一致
    refs = db.execute(
        "SELECT room_key, object_key, file_name FROM media_refs ORDER BY room_key, object_key"
    ).fetchall()
    missing: list[str] = []
    zero: list[str] = []
    ref_keys = set()
    for room_key, object_key, file_name in refs:
        ref_keys.add(object_key)
        p = media_path(media_root, object_key)
        if p is None:
            missing.append(f"{room_key}/{object_key}")
            continue
        if p.stat().st_size <= 0:
            zero.append(str(p.relative_to(media_root)))
    if missing:
        add(FAIL, "media_refs 文件存在性", f"缺失 {len(missing)} 个，例如：{missing[:5]}")
    else:
        add(OK, "media_refs 文件存在性", f"{len(refs)} 条全部找到")
    if zero:
        add(FAIL, "媒体零字节", f"{len(zero)} 个，例如：{zero[:5]}")
    else:
        add(OK, "媒体零字节", "0 个")

    # 名片二维码（profile.qr_path）不在 media_refs 里，单独核对。
    try:
        row = db.execute("SELECT qr_path FROM profile WHERE id=1").fetchone()
        qr_path = (row[0] if row else "") or ""
    except sqlite3.Error:
        qr_path = ""
    if qr_path:
        p = media_path(media_root, qr_path)
        add(OK if p else FAIL, "名片二维码",
            str(p.relative_to(media_root)) if p else f"缺失：{qr_path}")
    else:
        add(WARN, "名片二维码", "profile.qr_path 为空，未上传过名片码")

    hash_rows = db.execute(
        "SELECT object_key, sha256, size FROM media_hashes ORDER BY object_key"
    ).fetchall()
    hash_checked = 0
    hash_bad: list[str] = []
    for object_key, want_hash, want_size in hash_rows:
        p = media_path(media_root, object_key)
        if p is None:
            hash_bad.append(f"{object_key}（文件不存在）")
            continue
        if int(want_size or 0) and p.stat().st_size != int(want_size):
            hash_bad.append(f"{object_key}（大小 {p.stat().st_size} != {want_size}）")
            continue
        if sha256(p) != want_hash:
            hash_bad.append(f"{object_key}（SHA256 不一致）")
            continue
        hash_checked += 1
    if hash_bad:
        add(FAIL, "media_hashes 校验", f"{len(hash_bad)} 个异常，例如：{hash_bad[:5]}")
    else:
        add(OK, "media_hashes 校验", f"{hash_checked} 条大小/SHA256 一致")

    # 5) 文件总量、临时文件、旧安装包
    all_files = [p for p in media_root.rglob("*") if p.is_file()]
    total_bytes = sum(p.stat().st_size for p in all_files)
    part_files = [str(p.relative_to(media_root)) for p in all_files
                  if p.name.endswith((".part", ".tmp", ".download"))]
    releases = [p for p in (media_root / "releases").rglob("*")
                if p.is_file() and p.suffix.lower() == ".ipa"] if (media_root / "releases").is_dir() else []

    for key, got in [("media_files", len(all_files)), ("media_bytes", total_bytes)]:
        want = expected.get(key)
        if want is None:
            add(WARN, key, f"manifest 未提供，当前 {got}")
        elif int(want) == got:
            add(OK, key, str(got))
        else:
            add(FAIL, key, f"manifest={want}，当前={got}")

    add(OK if not part_files else FAIL, "临时媒体文件", "0 个" if not part_files else f"{len(part_files)} 个")
    if len(releases) == 1:
        add(OK, "releases 安装包", f"仅 1 个：{releases[0].name}（{releases[0].stat().st_size}B）")
    elif not releases:
        add(WARN, "releases 安装包", "没有 IPA；在线更新会 404")
    else:
        add(FAIL, "releases 安装包", f"存在 {len(releases)} 个，应只保留最新一个")

    # 未登记文件：houses/ 下若有孤儿，告警/按参数失败
    houses_root = media_root / "houses"
    extra = []
    if houses_root.is_dir():
        for p in houses_root.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(media_root).as_posix()
            if rel not in ref_keys:
                extra.append(rel)
    if extra:
        add(FAIL if args.strict_extra_media else WARN, "houses 未登记文件",
            f"{len(extra)} 个，例如：{extra[:5]}")
    else:
        add(OK, "houses 未登记文件", "0 个")

    # 6) HTTP 健康
    if args.skip_http:
        add(WARN, "HTTP 健康检查", "按 --skip-http 跳过")
    else:
        house_url = args.base_url.rstrip("/") + "/api/house/health"
        code, body = http_json(house_url)
        if code == 200 and isinstance(body, dict) and body.get("ok"):
            total_ok = int(body.get("total", -1)) == counts["houses"]
            add(OK if total_ok else FAIL, "HTTP /api/house/health",
                f"HTTP 200 total={body.get('total')} tower1={body.get('tower1')} tower2={body.get('tower2')}")
            add(OK if int(body.get("tower1", -1)) == counts["tower1"] else FAIL,
                "HTTP tower1", f"health={body.get('tower1')} db={counts['tower1']}")
            add(OK if int(body.get("tower2", -1)) == counts["tower2"] else FAIL,
                "HTTP tower2", f"health={body.get('tower2')} db={counts['tower2']}")
        else:
            add(FAIL, "HTTP /api/house/health", f"HTTP {code} {body}")

        code, body = http_json(args.base_url.rstrip("/") + "/api/meter/health")
        if code == 200 and isinstance(body, dict) and body.get("ok"):
            add(OK, "HTTP /api/meter/health",
                f"tenants={body.get('tenants')} enabled={body.get('enabled')}")
        else:
            add(FAIL, "HTTP /api/meter/health", f"HTTP {code} {body}")

        code, body = http_json(args.base_url.rstrip("/") + "/api/public/app-update")
        if code == 200 and isinstance(body, dict):
            add(OK, "HTTP /api/public/app-update",
                f"latestBuild={body.get('latestBuild')} size={body.get('sizeBytes')} "
                f"objectKey={body.get('objectKey')}")
        else:
            add(FAIL, "HTTP /api/public/app-update", f"HTTP {code} {body}")

    # 7) 汇总
    failed = [r for r in results if r[0] == FAIL]
    warned = [r for r in results if r[0] == WARN]
    print()
    print(f"合计：{len(results)} 项，PASS {len(results) - len(failed) - len(warned)}，"
          f"WARN {len(warned)}，FAIL {len(failed)}")
    if failed:
        print("阻断项：")
        for _, name, detail in failed:
            print(f"  - {name}: {detail}")
        return 1
    print("迁移验收通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
