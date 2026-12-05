#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""管理后台 · 服务器数据库备份与还原（admin_backup）

只处理 house-keeper 的 SQLite 主库（房源/账本/媒体引用/审计/outbox），
备份文件固定落在 <主库目录>/backups/db/。列表直接读文件，并统计每个
备份内含多少张表、多少行、多少媒体引用，方便后台判断“这份备份里有什么”。

还原采用 SQLite 官方 backup API 写回正在使用的连接；写前强制把当前库
再做一份 manual-before-restore 安全备份，失败可人工回滚。
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any


COUNT_TABLES = ["houses", "media_refs", "media_hashes", "ledger_events",
                "field_changes", "house_audit_log", "outbox"]


class BackupConsole:
    def __init__(self, house_store: Any) -> None:
        self.house_store = house_store
        self.db_path = Path(house_store.path)
        self.dir = self.db_path.parent / "backups" / "db"
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, name: str) -> Path | None:
        name = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
        if not name.endswith(".db") or name.startswith("."):
            return None
        p = (self.dir / name).resolve()
        try:
            p.relative_to(self.dir.resolve())
        except ValueError:
            return None
        return p

    def stats(self, path: Path) -> dict[str, Any]:
        out: dict[str, Any] = {"tables": {}, "totalRows": 0, "size": 0,
                               "error": ""}
        try:
            out["size"] = path.stat().st_size
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                names = [r[0] for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                for t in COUNT_TABLES:
                    if t in names:
                        n = int(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
                        out["tables"][t] = n
                        out["totalRows"] += n
            finally:
                con.close()
        except Exception as exc:
            out["error"] = str(exc)[:200]
        return out

    def list(self) -> dict[str, Any]:
        items = []
        for p in sorted(self.dir.glob("*.db"), key=lambda x: x.stat().st_mtime, reverse=True):
            st = p.stat()
            items.append({
                "name": p.name, "size": st.st_size,
                "date": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
                "stats": self.stats(p),
            })
        return {"ok": True, "dir": str(self.dir), "items": items,
                "liveSize": self.db_path.stat().st_size if self.db_path.exists() else 0,
                "liveStats": self.stats(self.db_path) if self.db_path.exists() else {}}

    def create(self) -> dict[str, Any]:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = self.dir / f"manual-{stamp}.db"
        tmp = target.with_suffix(".db.part")
        with self.house_store._lock:
            src = self.house_store._conn
            dst = sqlite3.connect(str(tmp))
            try:
                src.backup(dst)
            finally:
                dst.close()
        tmp.replace(target)
        return {"ok": True, "item": {"name": target.name,
                                     "date": time.strftime("%Y-%m-%d %H:%M:%S"),
                                     "size": target.stat().st_size,
                                     "stats": self.stats(target)}}

    def read(self, name: str) -> bytes | None:
        p = self._path(name)
        return p.read_bytes() if p and p.is_file() else None

    def delete(self, name: str) -> bool:
        p = self._path(name)
        if not p or not p.is_file():
            return False
        p.unlink()
        return True

    def restore(self, name: str, actor: str = "admin") -> dict[str, Any]:
        p = self._path(name)
        if not p or not p.is_file():
            return {"ok": False, "error": "backup_not_found"}
        before = self.dir / f"manual-before-restore-{time.strftime('%Y%m%d-%H%M%S')}.db"
        try:
            with self.house_store._lock:
                cur = self.house_store._conn
                safety = sqlite3.connect(str(before))
                try:
                    cur.backup(safety)
                finally:
                    safety.close()
                src = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
                try:
                    src.backup(cur)
                finally:
                    src.close()
                cur.commit()
            return {"ok": True, "restored": name, "safety": before.name,
                    "stats": self.stats(p), "actor": actor}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:300]}
