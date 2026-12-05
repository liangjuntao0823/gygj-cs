#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公寓管家 · 房源板块服务器权威存储（house_store）
================================================
用户 2026-11-25 拍板：SQLite + 8082 内模块化扩展。本模块只负责结构化数据，
媒体文件实体全部落服务器本地磁盘（houses/<房号>/），这里只存相对引用（object_key）。

设计要点：
* 服务器为唯一权威：客户端不再做拉合并，所有写操作走本模块，单事务内完成
  「写房源 + 修订号 +1 + 操作账本 + 字段 diff + outbox 变更事件」，保证一次
  改动必有一条可推送事件，不丢。
* 乐观锁：写入带期望修订号，被他人抢先则抛 RevisionConflict，客户端刷新后重试。
* 增量同步：房源带单调 revision，客户端按 since 拉取，避免全量。
* 标准库 sqlite3，零额外依赖；数据库文件 600，备份=复制文件。
"""

from __future__ import annotations

import json
import base64
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

import media_store as ms
import backup_store as bs

# 字段键 -> 中文名（账本与推送展示）
FIELD_LABELS: dict[str, str] = {
    "roomNo": "房号",
    "tower": "座",
    "landlord": "房东",
    "layout": "户型",
    "price": "租金",
    "password": "密码",
    "remark": "备注",
    "status": "状态",
}

STATUS_LABELS = {"available": "待租", "rented": "已租"}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS houses (
  room_key TEXT PRIMARY KEY,
  house_uid TEXT NOT NULL DEFAULT '',
  room_no TEXT NOT NULL,
  tower INTEGER NOT NULL,
  landlord TEXT NOT NULL DEFAULT '',
  layout TEXT NOT NULL DEFAULT '',
  price INTEGER NOT NULL DEFAULT 0,
  password TEXT NOT NULL DEFAULT '',
  remark TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'available',
  revision INTEGER NOT NULL DEFAULT 0,
  is_deleted INTEGER NOT NULL DEFAULT 0,
  deleted_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  updated_by TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS house_tombstones (
  room_key TEXT PRIMARY KEY,
  house_uid TEXT NOT NULL DEFAULT '',
  deleted_revision INTEGER NOT NULL,
  deleted_at TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT 'delete',
  moved_to TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_house_tombstones_rev ON house_tombstones(deleted_revision);
CREATE TABLE IF NOT EXISTS media_refs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_key TEXT NOT NULL,
  object_key TEXT NOT NULL,
  file_name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'image',
  sort_order INTEGER NOT NULL DEFAULT 0,
  UNIQUE(room_key, object_key)
);
CREATE TABLE IF NOT EXISTS media_deletions (
  room_key TEXT NOT NULL,
  object_key TEXT NOT NULL,
  house_uid TEXT NOT NULL DEFAULT '',
  deleted_revision INTEGER NOT NULL,
  deleted_at TEXT NOT NULL,
  deleted_by TEXT NOT NULL DEFAULT '',
  PRIMARY KEY(room_key, object_key)
);
CREATE INDEX IF NOT EXISTS idx_media_deletions_rev ON media_deletions(deleted_revision);
CREATE TABLE IF NOT EXISTS media_hashes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_key TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  file_name TEXT NOT NULL,
  object_key TEXT NOT NULL,
  size INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  UNIQUE(room_key, sha256)
);
CREATE TABLE IF NOT EXISTS house_audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL,
  room_key TEXT NOT NULL,
  field TEXT NOT NULL,
  old_value TEXT NOT NULL DEFAULT '',
  new_value TEXT NOT NULL DEFAULT '',
  operator TEXT NOT NULL DEFAULT '',
  ts TEXT NOT NULL,
  origin_device_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS ledger_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE,
  room_key TEXT NOT NULL,
  ts TEXT NOT NULL,
  operator TEXT NOT NULL,
  action TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  migrated INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS field_changes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL,
  field TEXT NOT NULL,
  old_value TEXT NOT NULL DEFAULT '',
  new_value TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL,
  room_key TEXT NOT NULL,
  action TEXT NOT NULL,
  operator TEXT NOT NULL,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  data TEXT NOT NULL DEFAULT '{}',
  origin_device_id TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS app_config (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL DEFAULT '{}',
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profile (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  name TEXT NOT NULL DEFAULT '',
  phone TEXT NOT NULL DEFAULT '',
  qr_path TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles (
  owner TEXT PRIMARY KEY,
  name TEXT NOT NULL DEFAULT '',
  phone TEXT NOT NULL DEFAULT '',
  qr_path TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS share_records (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_key TEXT NOT NULL DEFAULT '',
  ts TEXT NOT NULL,
  channel TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL DEFAULT '',
  operator TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT 'single',
  mode TEXT NOT NULL DEFAULT 'masked',
  owner TEXT NOT NULL DEFAULT '',
  room_keys TEXT NOT NULL DEFAULT '[]',
  token TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT '',
  phone TEXT NOT NULL DEFAULT '',
  expires_at INTEGER NOT NULL DEFAULT 0,
  revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS share_visits (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  share_id INTEGER NOT NULL DEFAULT 0,
  room_key TEXT NOT NULL DEFAULT '',
  mode TEXT NOT NULL DEFAULT '',
  ref TEXT NOT NULL DEFAULT '',
  visitor TEXT NOT NULL DEFAULT '',
  ip_hash TEXT NOT NULL DEFAULT '',
  ua TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS share_assets (
  asset TEXT PRIMARY KEY,
  share_id INTEGER NOT NULL DEFAULT 0,
  rel TEXT NOT NULL DEFAULT '',
  ts TEXT NOT NULL,
  UNIQUE(share_id, rel)
);
CREATE TABLE IF NOT EXISTS ops (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  category TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL DEFAULT '',
  result TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  room TEXT NOT NULL DEFAULT '',
  operator TEXT NOT NULL DEFAULT '',
  event_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_houses_rev ON houses(revision);
CREATE INDEX IF NOT EXISTS idx_media_room ON media_refs(room_key);
CREATE INDEX IF NOT EXISTS idx_ledger_room ON ledger_events(room_key);
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status);
CREATE INDEX IF NOT EXISTS idx_ops_id ON ops(id);
"""


class RevisionConflict(Exception):
    """乐观锁冲突：房源修订号已被他人推进。"""

    def __init__(self, room_key: str, expected: int, actual: int):
        super().__init__(f"revision conflict {room_key}: expect {expected} actual {actual}")
        self.room_key = room_key
        self.expected = expected
        self.actual = actual


class HouseNotFound(Exception):
    def __init__(self, room_key: str):
        super().__init__(f"house not found: {room_key}")
        self.room_key = room_key


class DuplicateHouse(Exception):
    """新增房源时房号已存在（同一座同一房号唯一）。"""
    def __init__(self, room_key: str, existing: dict[str, Any]):
        super().__init__(f"duplicate room: {room_key}")
        self.room_key = room_key
        self.existing = existing


class FieldConflict(Exception):
    """字段级合并失败：同一字段客户端与服务器都基于同一 base 改成了不同值。"""

    __test__ = False  # 不是 unittest 测试类；避免 pytest 误收集

    def __init__(self, room_key: str, conflicts: list[dict[str, Any]]):
        super().__init__(f"field conflict {room_key}: "
                         + ",".join(c["field"] for c in conflicts))
        self.room_key = room_key
        self.conflicts = conflicts


class StaleHouse(Exception):
    """房源代际已变化：同一房号被删除后重录，旧页面/旧媒体操作必须失败。

    room_key 只是“当前这一代”的主键；house_uid 才是不可变代际标识。
    旧客户端不带 uid 时仍走 revision 校验，保持兼容。
    """

    def __init__(self, room_key: str, expected_uid: str, actual_uid: str,
                 existing: dict[str, Any] | None = None):
        super().__init__(f"stale house {room_key}: expect uid {expected_uid!r} "
                         f"actual {actual_uid!r}")
        self.room_key = room_key
        self.expected_uid = expected_uid
        self.actual_uid = actual_uid
        self.existing = existing or {}


def now_local() -> datetime:
    # 服务器为东八区，统一本地时间，便于人工排查
    return datetime.now(timezone(timedelta(hours=8)))


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S+08:00")


def human_time(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M")


def _display(field: str, value: Any) -> str:
    if field == "status":
        return STATUS_LABELS.get(str(value), str(value))
    if field == "tower":
        return f"{value}座"
    return str(value)


class HouseStore:
    """SQLite 房源权威存储；线程安全（连接 check_same_thread=False + 全局锁）。"""

    def __init__(self, db_path: str | Path, media_root: str | Path | None = None,
                 backup_root: str | Path | None = None):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.media = ms.MediaStore(media_root or (self.path.parent / "media"))
        self.backup_root = Path(backup_root or (self.path.parent / "backups"))
        self.db_backup_dir = self.backup_root / "db"
        self.backups = bs.BackupStore(self.backup_root)
        from share_auth import ShareSigner
        self.share_signer = ShareSigner(self.path.parent / "share_secret")
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._migrate_share_schema()
            self._migrate_house_schema()
            self._conn.commit()
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _migrate_house_schema(self) -> None:
        """老库平滑升级：补不可变 house_uid 与媒体删除墓碑。

        house_uid 只在“同一房号被硬删后重录”时变化；存量行补一个稳定随机值，
        不能按 room_key 生成（否则删后重录拿到同一个 uid，旧页面又能写新房价）。
        """
        for table in ("houses", "house_tombstones"):
            existing = {r["name"] for r in self._conn.execute(
                f"PRAGMA table_info({table})").fetchall()}
            if "house_uid" not in existing:
                self._conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN house_uid TEXT NOT NULL DEFAULT ''")
        # 存量房源与墓碑各自补随机代际；同房号的旧墓碑无法知道被谁重建，
        # 留空即可，后续删除会写入真实 uid，旧墓碑只用于增量删除通知。
        self._conn.execute(
            "UPDATE houses SET house_uid=lower(hex(randomblob(16))) WHERE house_uid=''")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS media_deletions ("
            "room_key TEXT NOT NULL, object_key TEXT NOT NULL,"
            "house_uid TEXT NOT NULL DEFAULT '', deleted_revision INTEGER NOT NULL,"
            "deleted_at TEXT NOT NULL, deleted_by TEXT NOT NULL DEFAULT '',"
            "PRIMARY KEY(room_key, object_key))")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_deletions_rev "
            "ON media_deletions(deleted_revision)")
        # 操作日志补 event_id：旧客户端连续单文件删除时，同一个动作的账本/日志
        # 需要用同一个 event_id 合并成一条，而不是按文件各写一条。
        ops_cols = {r["name"] for r in self._conn.execute(
            "PRAGMA table_info(ops)").fetchall()}
        if "event_id" not in ops_cols:
            self._conn.execute(
                "ALTER TABLE ops ADD COLUMN event_id TEXT NOT NULL DEFAULT ''")

    def _migrate_share_schema(self) -> None:
        """老库平滑升级：share_records 补字段，不改已有记录。"""
        columns = {
            "kind": "TEXT NOT NULL DEFAULT 'single'",
            "mode": "TEXT NOT NULL DEFAULT 'masked'",
            "owner": "TEXT NOT NULL DEFAULT ''",
            "room_keys": "TEXT NOT NULL DEFAULT '[]'",
            "token": "TEXT NOT NULL DEFAULT ''",
            "url": "TEXT NOT NULL DEFAULT ''",
            "name": "TEXT NOT NULL DEFAULT ''",
            "phone": "TEXT NOT NULL DEFAULT ''",
            "expires_at": "INTEGER NOT NULL DEFAULT 0",
            "revoked": "INTEGER NOT NULL DEFAULT 0",
        }
        existing = {r["name"] for r in self._conn.execute(
            "PRAGMA table_info(share_records)").fetchall()}
        for name, ddl in columns.items():
            if name not in existing:
                self._conn.execute(f"ALTER TABLE share_records ADD COLUMN {name} {ddl}")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_share_token ON share_records(token)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_share_owner ON share_records(owner)")
        # b44：名片从全局单例改为按服务器账号（owner）隔离。
        # 老库把原来 id=1 的一条迁到 owner=''，第一次带 owner 访问时再认领给当前账号。
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS profiles ("
            "owner TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',"
            "phone TEXT NOT NULL DEFAULT '', qr_path TEXT NOT NULL DEFAULT '',"
            "updated_at TEXT NOT NULL)")
        old = self._conn.execute(
            "SELECT name,phone,qr_path,updated_at FROM profile WHERE id=1").fetchone()
        if old is not None:
            self._conn.execute(
                "INSERT OR IGNORE INTO profiles(owner,name,phone,qr_path,updated_at) "
                "VALUES ('',?,?,?,?)",
                (old["name"], old["phone"], old["qr_path"], old["updated_at"]))
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_share_visit_ts ON share_visits(ts)")
        # b30：脱敏分享的媒体资产别名表；老库启动时补建，不改历史记录。
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS share_assets ("
            "asset TEXT PRIMARY KEY, share_id INTEGER NOT NULL DEFAULT 0,"
            "rel TEXT NOT NULL DEFAULT '', ts TEXT NOT NULL, UNIQUE(share_id, rel))")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_share_asset_sid ON share_assets(share_id)")

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------
    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "roomKey": row["room_key"],
            "houseUid": row["house_uid"] if "house_uid" in row.keys() else "",
            "roomNo": row["room_no"],
            "tower": row["tower"],
            "landlord": row["landlord"],
            "layout": row["layout"],
            "price": row["price"],
            "password": row["password"],
            "remark": row["remark"],
            "status": row["status"],
            "revision": row["revision"],
            "isDeleted": bool(row["is_deleted"]),
            "deletedAt": row["deleted_at"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "updatedBy": row["updated_by"],
        }

    @contextmanager
    def _transaction(self):
        """把一次写操作包在锁内事务里：任何异常先回滚，绝不把半截改动留给下一次写入。

        方法内部仍保留显式 commit()：正常路径提交；异常路径由这里统一 rollback。
        """
        try:
            yield
        except Exception:
            try:
                if self._conn.in_transaction:
                    self._conn.rollback()
            except Exception:
                pass
            raise

    def _check_generation(self, room_key: str, existing: sqlite3.Row,
                          expected_house_uid: str = "",
                          expected_revision: int | None = None) -> None:
        actual_uid = str(existing["house_uid"] or "") if "house_uid" in existing.keys() else ""
        if expected_house_uid and actual_uid and expected_house_uid != actual_uid:
            raise StaleHouse(room_key, expected_house_uid, actual_uid,
                             self._row_to_dict(existing))
        if expected_revision is not None and int(existing["revision"]) != int(expected_revision):
            raise RevisionConflict(room_key, int(expected_revision),
                                   int(existing["revision"]))

    def _media(self, conn: sqlite3.Connection, room_key: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT object_key, file_name, kind, sort_order FROM media_refs "
            "WHERE room_key=? ORDER BY sort_order, id", (room_key,)).fetchall()
        return [{"objectKey": r["object_key"], "fileName": r["file_name"],
                 "kind": r["kind"], "sortOrder": r["sort_order"]} for r in rows]

    def get_house(self, room_key: str, with_media: bool = True) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM houses WHERE room_key=?", (room_key,)).fetchone()
            if row is None:
                return None
            doc = self._row_to_dict(row)
            if with_media:
                doc["media"] = self._media(self._conn, room_key)
            return doc

    def _media_map(self, conn: sqlite3.Connection,
                   room_keys: list[str]) -> dict[str, list[dict[str, Any]]]:
        """一次批量查媒体引用，避免 list_houses / public_rooms 的 N+1。"""
        out: dict[str, list[dict[str, Any]]] = {k: [] for k in room_keys}
        if not room_keys:
            return out
        # SQLite 参数上限保守按 500 分批，200+ 套房源也不会退化回逐套查询。
        for i in range(0, len(room_keys), 500):
            chunk = room_keys[i:i + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT room_key, object_key, file_name, kind, sort_order "
                f"FROM media_refs WHERE room_key IN ({placeholders}) "
                "ORDER BY sort_order, id", chunk).fetchall()
            for r in rows:
                out.setdefault(r["room_key"], []).append({
                    "objectKey": r["object_key"], "fileName": r["file_name"],
                    "kind": r["kind"], "sortOrder": r["sort_order"]})
        return out

    def _top_revision(self, conn) -> int:
        """全库最高版本号：房源修订与墓碑删除修订取最大值。

        删除也必须推进全局修订号；否则客户端 since=当前最高时会永远收不到
        删除事件。改号仍复用新房源的修订号，墓碑与新房源同版本一起下发。
        """
        row = conn.execute(
            "SELECT MAX(m) AS m FROM ("
            "SELECT COALESCE(MAX(revision),0) AS m FROM houses "
            "UNION ALL SELECT COALESCE(MAX(deleted_revision),0) AS m FROM house_tombstones"
            ")").fetchone()
        return int(row["m"] or 0)

    def top_revision(self) -> int:
        """b42：SSE 长连接读取当前全库最高修订号。"""
        with self._lock:
            return self._top_revision(self._conn)

    # ---- b79：轻量变化清单 / 房号快照 ---------------------------------
    # 旧 list_houses 即使增量也会把每套房的密码和完整 media 数组带回来。
    # 日常同步只需要“哪套房、哪个 revision、几个媒体”，详情按需单套取。

    @staticmethod
    def _encode_change_cursor(revision: int, room_key: str) -> str:
        raw = json.dumps([int(revision), str(room_key)],
                         ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @staticmethod
    def _decode_change_cursor(cursor: str | None) -> tuple[int, str] | None:
        raw = str(cursor or "").strip()
        if not raw:
            return None
        try:
            padded = raw + "=" * (-len(raw) % 4)
            value = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
            if isinstance(value, list) and len(value) == 2:
                return int(value[0]), str(value[1])
        except Exception:
            pass
        raise ValueError("bad cursor")

    def changes(self, since: int | None = 0, until: int | None = None,
                cursor: str | None = None, limit: int = 500) -> dict[str, Any]:
        """只返回 revision 摘要和墓碑，不返回密码、媒体数组。

        - since 为空/负数/大于当前最高版本：客户端没有可信基线，resetRequired=True，
          应改走 keys 全量房号快照，而不是把当前内容当成“没有变化”。
        - until 固定首次请求的快照，后续翻页不变，避免翻页期间新增导致漂移。
        - 墓碑最多 500 条；超过则 complete=False，客户端改走 keys 对账，绝不静默漏删。
        """
        limit = max(1, min(500, int(limit or 500)))
        with self._lock:
            current_top = self._top_revision(self._conn)
            reset_required = since is None or int(since) < 0 or int(since) > current_top
            if reset_required:
                return {"serverTime": iso(now_local()), "topRevision": current_top,
                        "currentTopRevision": current_top, "houses": [],
                        "deleted": [], "deletedTotal": 0, "deletedHasMore": False,
                        "nextCursor": "", "complete": True, "resetRequired": True,
                        "count": 0}
            since_i = int(since)
            effective_until = int(until) if until is not None else current_top
            cursor_value = self._decode_change_cursor(cursor)
            cond = ["h.revision > ?", "h.revision <= ?"]
            params: list[Any] = [since_i, effective_until]
            if cursor_value is not None:
                cr, ck = cursor_value
                cond.append("(h.revision > ? OR (h.revision = ? AND h.room_key > ?))")
                params.extend([cr, cr, ck])
            sql = (
                "SELECT h.room_key, h.house_uid, h.revision, h.is_deleted, "
                "h.updated_at, h.updated_by, COALESCE(m.media_count, 0) AS media_count "
                "FROM houses h LEFT JOIN ("
                "  SELECT room_key, COUNT(*) AS media_count FROM media_refs GROUP BY room_key"
                ") m ON m.room_key = h.room_key "
                "WHERE " + " AND ".join(cond) +
                " ORDER BY h.revision, h.room_key LIMIT ?")
            fetched = self._conn.execute(sql, params + [limit + 1]).fetchall()
            has_extra = len(fetched) > limit
            rows = fetched[:limit]
            next_cursor = ""
            if has_extra and rows:
                last = rows[-1]
                next_cursor = self._encode_change_cursor(
                    int(last["revision"]), str(last["room_key"]))
            houses = [{
                "roomKey": r["room_key"],
                "houseUid": r["house_uid"] if "house_uid" in r.keys() else "",
                "revision": int(r["revision"]),
                "isDeleted": bool(r["is_deleted"]),
                "mediaCount": int(r["media_count"] or 0),
                "updatedAt": r["updated_at"],
                "updatedBy": r["updated_by"],
            } for r in rows]

            dcond = ["deleted_revision > ?", "deleted_revision <= ?"]
            dparams: list[Any] = [since_i, effective_until]
            deleted_total = int(self._conn.execute(
                "SELECT COUNT(*) AS c FROM house_tombstones WHERE " + " AND ".join(dcond),
                dparams).fetchone()["c"])
            deleted_rows = self._conn.execute(
                "SELECT * FROM house_tombstones WHERE " + " AND ".join(dcond) +
                " ORDER BY deleted_revision, room_key LIMIT 501", dparams).fetchall()
            deleted_has_more = len(deleted_rows) > 500
            deleted = [{
                "roomKey": r["room_key"],
                "houseUid": r["house_uid"] if "house_uid" in r.keys() else "",
                "deletedRevision": int(r["deleted_revision"]),
                "deletedAt": r["deleted_at"],
                "reason": r["reason"],
                "movedTo": r["moved_to"],
            } for r in deleted_rows[:500]]
            return {"serverTime": iso(now_local()), "topRevision": effective_until,
                    "currentTopRevision": current_top, "houses": houses,
                    "deleted": deleted, "deletedTotal": deleted_total,
                    "deletedHasMore": deleted_has_more,
                    "nextCursor": next_cursor,
                    "complete": not has_extra and not deleted_has_more,
                    "resetRequired": False, "count": len(houses)}

    def keys_snapshot(self, limit: int | None = None,
                      cursor: str | None = None) -> dict[str, Any]:
        """全量房号 + 每套 revision 的轻量快照，用于启动/24h 兜底核对。

        不含密码、不含媒体数组；245 套也只有几十 KB。limit/cursor 用于大房源量时分页，
        不传 limit 保持旧行为（一次返回全部）。客户端必须翻到 complete=true 才能做删除对账。
        """
        with self._lock:
            current_top = self._top_revision(self._conn)
            # b82：整轮快照固定在第一页的 topRevision。翻页期间有人写入时，
            # 新 revision 不属于本次快照，不能让客户端把游标推到新 top 后漏房。
            until = current_top
            conds = ["h.revision <= ?"]
            params: list[Any] = [current_top]
            if cursor:
                tower, room_no, room_key, cursor_until = self._decode_keys_cursor(cursor)
                if cursor_until is not None:
                    until = cursor_until
                conds[0] = "h.revision <= ?"
                params = [until, tower, tower, room_no, tower, room_no, room_key]
                conds.append("(h.tower > ? OR (h.tower = ? AND h.room_no > ?) "
                             "OR (h.tower = ? AND h.room_no = ? AND h.room_key > ?))")
            where = "WHERE " + " AND ".join(conds)
            page_limit = None if limit is None else max(1, min(500, int(limit)))
            sql = (
                "SELECT h.room_key, h.house_uid, h.revision, h.is_deleted, "
                "h.updated_at, h.tower, h.room_no, COALESCE(m.media_count, 0) AS media_count "
                "FROM houses h LEFT JOIN ("
                "  SELECT room_key, COUNT(*) AS media_count FROM media_refs GROUP BY room_key"
                ") m ON m.room_key = h.room_key "
                + where +
                " ORDER BY h.tower, h.room_no, h.room_key")
            if page_limit is not None:
                sql += " LIMIT ?"
                params.append(page_limit + 1)
            rows = self._conn.execute(sql, params).fetchall()
            has_more = page_limit is not None and len(rows) > page_limit
            page_rows = rows[:page_limit] if page_limit is not None else rows
            houses = [{
                "roomKey": r["room_key"],
                "houseUid": r["house_uid"] if "house_uid" in r.keys() else "",
                "revision": int(r["revision"]),
                "isDeleted": bool(r["is_deleted"]),
                "mediaCount": int(r["media_count"] or 0),
                "updatedAt": r["updated_at"],
            } for r in page_rows]
            next_cursor = ""
            if has_more and page_rows:
                last = page_rows[-1]
                next_cursor = self._encode_keys_cursor(
                    int(last["tower"]), str(last["room_no"]), str(last["room_key"]), until)
            return {"serverTime": iso(now_local()), "topRevision": until,
                    "currentTopRevision": current_top, "houses": houses,
                    "count": len(houses), "complete": not has_more,
                    "nextCursor": next_cursor}

    @staticmethod
    def _encode_cursor(tower: int, room_no: str, room_key: str) -> str:
        raw = json.dumps([int(tower), str(room_no), str(room_key)],
                         ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @staticmethod
    def _decode_cursor(cursor: str | None) -> tuple[int, str, str] | None:
        raw = str(cursor or "").strip()
        if not raw:
            return None
        try:
            padded = raw + "=" * (-len(raw) % 4)
            value = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
            if (isinstance(value, list) and len(value) == 3):
                return int(value[0]), str(value[1]), str(value[2])
        except Exception:
            pass
        raise ValueError("bad cursor")

    @staticmethod
    def _encode_keys_cursor(tower: int, room_no: str, room_key: str,
                            until: int) -> str:
        """b82：keys 游标带快照 until，保证整轮翻页都停在同一版本。"""
        raw = json.dumps([int(tower), str(room_no), str(room_key), int(until)],
                         ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @staticmethod
    def _decode_keys_cursor(cursor: str | None) -> tuple[int, str, str, int | None]:
        """兼容 b81 的三元游标：没有 until 时由调用方按当前 top 兜底。"""
        raw = str(cursor or "").strip()
        if not raw:
            raise ValueError("bad cursor")
        try:
            padded = raw + "=" * (-len(raw) % 4)
            value = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
            if isinstance(value, list) and len(value) == 4:
                return int(value[0]), str(value[1]), str(value[2]), int(value[3])
            if isinstance(value, list) and len(value) == 3:
                return int(value[0]), str(value[1]), str(value[2]), None
        except Exception:
            pass
        raise ValueError("bad cursor")

    def list_houses(self, since: int | None = None,
                    include_deleted: bool = False,
                    offset: int = 0, limit: int | None = None,
                    until: int | None = None, deleted_only: bool = False,
                    deleted_offset: int = 0,
                    cursor: str | None = None) -> dict[str, Any]:
        """房源清单，支持增量 + 固定快照分页。

        since: 只返回 revision > since 的房源；同时返回 deleted 里的墓碑。
        until: 服务器快照版本。首次分页时由客户端带回，后续只翻到该版本。
        cursor: keyset 游标（tower/room_no/room_key），用于替换 offset 分页。
                keyset 在翻页期间删除已读行不会让后页前移漏房；旧 page/offset
                参数仍保留给旧客户端。
        topRevision: 本次快照最高版本号（固定 until）。
        currentTopRevision: 服务器此刻真实最高版本号；翻页期间发生变化说明
                快照可能被并发改过，客户端必须放弃 pruneLocalOrphans。
        """
        offset = max(0, int(offset or 0))
        deleted_offset = max(0, int(deleted_offset or 0))
        if limit is not None:
            limit = max(1, min(500, int(limit)))
        cursor_value = self._decode_cursor(cursor)
        with self._lock:
            current_top = self._top_revision(self._conn)
            # 分页请求必须固定快照，否则第一页之后新增行会让 offset/keyset 含义漂移。
            effective_until = int(until) if until is not None else (
                current_top if limit is not None else None)
            cond, params = [], []
            if since is not None:
                cond.append("revision > ?")
                params.append(int(since))
            if effective_until is not None:
                cond.append("revision <= ?")
                params.append(int(effective_until))
            if not include_deleted:
                cond.append("is_deleted = 0")
            # total 必须是“整个快照”的套数，不能把 keyset 游标条件算进去；
            # 否则第二页 total 只剩剩余几套，客户端会误判清单不完整、永远不敢清孤儿。
            snapshot_cond, snapshot_params = list(cond), list(params)
            if cursor_value is not None:
                ct, cn, ck = cursor_value
                cond.append("(tower > ? OR (tower=? AND room_no > ?) "
                            "OR (tower=? AND room_no=? AND room_key > ?))")
                params.extend([ct, ct, cn, ct, cn, ck])
            base = "SELECT * FROM houses"
            if cond:
                base += " WHERE " + " AND ".join(cond)
            total = 0 if deleted_only else int(self._conn.execute(
                "SELECT COUNT(*) AS c FROM houses"
                + ((" WHERE " + " AND ".join(snapshot_cond)) if snapshot_cond else ""),
                snapshot_params).fetchone()["c"])
            next_cursor = ""
            if deleted_only:
                rows = []
            else:
                sql = base + " ORDER BY tower, room_no, room_key"
                page_params = list(params)
                if limit is not None:
                    # 多取一条判断 hasMore；keyset 与 offset 都适用。
                    sql += " LIMIT ?" if cursor_value is not None else " LIMIT ? OFFSET ?"
                    page_params.append(limit + 1)
                    if cursor_value is None:
                        page_params.append(offset)
                fetched = self._conn.execute(sql, page_params).fetchall()
                has_extra = bool(limit is not None and len(fetched) > limit)
                rows = fetched[:limit] if limit is not None else fetched
                if has_extra and rows:
                    last = rows[-1]
                    next_cursor = self._encode_cursor(
                        int(last["tower"]), str(last["room_no"]), str(last["room_key"]))
            media_map = self._media_map(self._conn, [r["room_key"] for r in rows])
            houses = []
            for row in rows:
                d = self._row_to_dict(row)
                d["media"] = media_map.get(row["room_key"], [])
                houses.append(d)

            deleted: list[dict[str, Any]] = []
            deleted_total = 0
            if since is not None or deleted_only:
                dcond, dparams = (["deleted_revision > ?"], [int(since)]) if since is not None else ([], [])
                if effective_until is not None:
                    dcond.append("deleted_revision <= ?")
                    dparams.append(int(effective_until))
                dwhere = (" WHERE " + " AND ".join(dcond)) if dcond else ""
                deleted_total = int(self._conn.execute(
                    "SELECT COUNT(*) AS c FROM house_tombstones" + dwhere,
                    dparams).fetchone()["c"])
                dsql = ("SELECT * FROM house_tombstones" + dwhere
                        + " ORDER BY deleted_revision, room_key")
                # 墓碑通常很少；最多回 500 条，客户端按 deletedOffset/nextDeletedOffset 续读。
                dparams2 = list(dparams) + [500, deleted_offset]
                dsql += " LIMIT ? OFFSET ?"
                for r in self._conn.execute(dsql, dparams2).fetchall():
                    deleted.append({
                        "roomKey": r["room_key"],
                        "houseUid": r["house_uid"] if "house_uid" in r.keys() else "",
                        "deletedRevision": int(r["deleted_revision"]),
                        "deletedAt": r["deleted_at"],
                        "reason": r["reason"],
                        "movedTo": r["moved_to"],
                    })

            top = int(effective_until) if effective_until is not None else current_top
            page = (offset // limit) if (limit and cursor_value is None) else 0
            has_more = bool(next_cursor) if cursor_value is not None else bool(
                limit is not None and offset + len(houses) < total)
            deleted_has_more = deleted_total > deleted_offset + len(deleted)
            return {"serverTime": iso(now_local()), "topRevision": top,
                    "currentTopRevision": current_top,
                    "total": total, "count": len(houses), "houses": houses,
                    "deleted": deleted, "deletedTotal": deleted_total,
                    "deletedHasMore": deleted_has_more,
                    "nextDeletedOffset": (deleted_offset + len(deleted)
                                          if deleted_has_more else 0),
                    "page": page, "pageSize": limit or total,
                    "offset": offset, "hasMore": has_more,
                    "nextCursor": next_cursor}

    def audit_log(self, room_key: str = "", limit: int = 100) -> list[dict[str, Any]]:
        """字段级审计：独立于账本保留，硬删后仍可查。"""
        limit = max(1, min(500, int(limit or 100)))
        with self._lock:
            if room_key:
                rows = self._conn.execute(
                    "SELECT * FROM house_audit_log WHERE room_key=? "
                    "ORDER BY id DESC LIMIT ?", (room_key, limit)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM house_audit_log ORDER BY id DESC LIMIT ?",
                    (limit,)).fetchall()
        return [{"id": r["id"], "eventId": r["event_id"], "roomKey": r["room_key"],
                 "field": r["field"], "fieldLabel": FIELD_LABELS.get(r["field"], r["field"]),
                 "oldValue": r["old_value"], "newValue": r["new_value"],
                 "operator": r["operator"], "ts": r["ts"],
                 "originDeviceId": r["origin_device_id"]} for r in rows]

    def ledger(self, room_key: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ledger_events WHERE room_key=? ORDER BY seq DESC",
                (room_key,)).fetchall()
            out = []
            for r in rows:
                changes = self._conn.execute(
                    "SELECT field, old_value, new_value FROM field_changes "
                    "WHERE event_id=?", (r["id"],)).fetchall()
                out.append({
                    "id": r["id"], "ts": r["ts"], "operator": r["operator"],
                    "action": r["action"], "detail": r["detail"],
                    "migrated": bool(r["migrated"]),
                    "fieldChanges": [{"field": c["field"],
                                      "oldValue": c["old_value"],
                                      "newValue": c["new_value"]} for c in changes],
                })
            return out

    def append_ledger_event(self, room_key: str, event: dict[str, Any],
                            operator: str = "",
                            expected_house_uid: str = "") -> dict[str, Any]:
        """追加一条真实账本事件（append-only，按事件 id 幂等去重）。
        账本事件只作操作留痕，不进 outbox、不触发实时广播。"""
        room_key = str(room_key or "").strip()
        if not room_key:
            raise ValueError("roomKey required")
        event_id = str(event.get("id") or "").strip() or secrets.token_hex(8)
        with self._lock:
            conn = self._conn
            existing = conn.execute("SELECT * FROM houses WHERE room_key=?",
                                    (room_key,)).fetchone()
            if existing is None:
                raise HouseNotFound(room_key)
            self._check_generation(room_key, existing, expected_house_uid)
            already = conn.execute(
                "SELECT 1 FROM ledger_events WHERE id=?", (event_id,)).fetchone()
            if already:
                return {"id": event_id, "deduplicated": True}
            ts = str(event.get("ts") or iso(now_local()))
            op = str(event.get("operator") or operator or "未知用户")
            action = str(event.get("action") or "")
            detail = str(event.get("detail") or "")
            migrated = 1 if event.get("migrated") in (True, 1, "1", "true", "True") else 0
            # 媒体账本事件必须等媒体真正落盘后才能接收。
            # 旧客户端在视频上传开始前就写「新增视频」；上传中断时事件已经进了账本，
            # 后台看起来有视频、实际 media_refs 为空。这里按 kind 校验，媒体没到就拒绝，
            # 客户端会把它留在 pending，等上传成功后的 syncPending 再补上。
            if not migrated:
                required = {"新增视频": "video", "新增图片": "image"}.get(action)
                media_kinds = {str(r["kind"] or "image") for r in conn.execute(
                    "SELECT kind FROM media_refs WHERE room_key=?", (room_key,)).fetchall()}
                if required and required not in media_kinds:
                    raise ValueError("media not uploaded")
                if action == "新增媒体" and not media_kinds:
                    raise ValueError("media not uploaded")
            conn.execute(
                "INSERT OR IGNORE INTO ledger_events "
                "(id,room_key,ts,operator,action,detail,migrated) "
                "VALUES (?,?,?,?,?,?,?)",
                (event_id, room_key, ts, op, action, detail, migrated))
            for ch in event.get("fieldChanges") or []:
                conn.execute(
                    "INSERT OR IGNORE INTO field_changes "
                    "(event_id,field,old_value,new_value) VALUES (?,?,?,?)",
                    (event_id, str(ch.get("field") or ""),
                     str(ch.get("oldValue") or ""), str(ch.get("newValue") or "")))
            conn.commit()
            return {"id": event_id, "deduplicated": False}

    # ------------------------------------------------------------------
    # 写入：新增 / 编辑（核心）
    # ------------------------------------------------------------------
    def upsert_house(self, payload: dict[str, Any], operator: str,
                     origin_device_id: str = "",
                     expected_revision: int | None = None,
                     notify_scope: str = "all",
                     notify_user_token: str = "",
                     create_only: bool = False, force: bool = False,
                     merge_duplicate: bool = False) -> dict[str, Any]:
        """新增或更新一套房源。payload 字段用客户端命名（roomNo/tower/...）。

        2026-11-27 字段级合并：
        * 客户端可带 `base`（编辑前服务器快照字段）与 `baseMedia`（编辑前媒体 objectKey）。
        * 服务器按三路比较：客户端改且服务器没改 → 接受；客户端没改 → 保留服务器；
          两边都改同一字段且值不同 → 抛 FieldConflict（返回明细，不覆盖）。
        * 媒体按「服务器现有 ∪ 本次新增 − 显式删除」合并，避免分享扩展/多设备
          只带自己的媒体清单时把别人的照片合并掉。
        * 不带 base 的旧客户端仍走 expectedRevision 全量 CAS，行为不变。
        """
        room_key = str(payload.get("roomKey") or "").strip()
        if not room_key:
            raise ValueError("roomKey required")
        client_uid = str(payload.get("houseUid") or payload.get("house_uid") or "").strip()
        fields = {
            "roomNo": str(payload.get("roomNo") or room_key),
            "tower": int(payload.get("tower") or 1),
            "landlord": str(payload.get("landlord") or ""),
            "layout": str(payload.get("layout") or ""),
            "price": int(payload.get("price") or 0),
            "password": str(payload.get("password") or ""),
            "remark": str(payload.get("remark") or ""),
            "status": str(payload.get("status") or "available"),
        }
        self._validate_fields(room_key, fields)
        media = payload.get("media") or []
        base = payload.get("base") if isinstance(payload.get("base"), dict) else None
        # b31：字段级写入协议。客户端只提交本次真正改动的字段名，
        # 服务器只把这些字段覆盖到现有行；未提交字段一律保留服务器当前值。
        # 这解决了“编辑页持有旧快照，保存备注时把别人刚改的租金回滚”的问题。
        changed_fields = payload.get("changed")
        changed_set: set[str] | None = None
        if isinstance(changed_fields, list):
            allowed = {"roomNo", "tower", "landlord", "layout", "price",
                       "password", "remark", "status"}
            changed_set = {str(x) for x in changed_fields if str(x) in allowed}
        base_media = payload.get("baseMedia") if isinstance(payload.get("baseMedia"), list) else None
        base_revision: int | None = None
        if isinstance(payload.get("baseRevision"), int):
            base_revision = int(payload["baseRevision"])
        elif base is not None and isinstance(base.get("revision"), int):
            base_revision = int(base["revision"])
        removed_media = {
            str(x) for x in (payload.get("removedMedia") or []) if str(x or "")
        }
        with self._lock, self._transaction():
            conn = self._conn
            existing = conn.execute(
                "SELECT * FROM houses WHERE room_key=?", (room_key,)).fetchone()
            now = now_local()
            if existing is not None and create_only:
                # 两个账号同时新增同一房号：默认合并到服务器已有房源。
                # 只有“真新建”才允许跨代合并；编辑旧页面拿旧 UID 仍必须 409。
                if merge_duplicate:
                    actual_uid = str(existing["house_uid"] or "")
                    if client_uid and actual_uid and client_uid != actual_uid:
                        true_create = (base is None and base_revision is None
                                       and expected_revision is None)
                        if not true_create:
                            raise StaleHouse(room_key, client_uid, actual_uid,
                                             self._row_to_dict(existing))
                    return self._merge_duplicate(
                        conn, existing, room_key, fields, media, operator,
                        origin_device_id, now, notify_scope, notify_user_token)
                doc = self._row_to_dict(existing)
                raise DuplicateHouse(room_key, doc)
            if existing is None:
                # 另一台设备已把这套房“双端删除”后，本机仍拿着旧修订号提交编辑：
                # 不能当新房价插回去（否则就是用户最怕的“删了又复活”）。
                # expectedRevision 只在编辑既有房源时携带；真新建不会带。
                if expected_revision is not None:
                    raise RevisionConflict(room_key, expected_revision, 0)
                return self._insert(conn, room_key, fields, media, operator,
                                    origin_device_id, now, notify_scope,
                                    notify_user_token, house_uid=client_uid)
            # 代际校验：A 旧页面拿旧 houseUid 编辑 B 删后重录的新房，必须 409。
            actual_uid = str(existing["house_uid"] or "")
            if client_uid and actual_uid and client_uid != actual_uid:
                raise StaleHouse(room_key, client_uid, actual_uid,
                                 self._row_to_dict(existing))
            if base is not None:
                if changed_set is not None:
                    # b31 字段级：只覆盖本次改动字段，其余保留服务器当前值。
                    # b37：写入前比对 base 与服务器当前值；不一致且客户端确实改成
                    # 不同值时返回 field_conflict，由用户选择仍然覆盖/放弃修改。
                    fields = self._apply_changed_fields(
                        conn, room_key, existing, fields, changed_set, base, force)
                else:
                    # 兼容 b30 及更早客户端：没有 changed 清单，继续三路合并。
                    fields = self._merge_fields(
                        conn, room_key, existing, fields, base, force)
                merged_media = self._merge_media(
                    conn, room_key, media, base_media, removed_media,
                    base_revision=base_revision, house_uid=actual_uid)
                return self._update(conn, existing, room_key, fields, merged_media,
                                    operator, origin_device_id, now, None,
                                    notify_scope, notify_user_token)
            if removed_media:
                media = [m for m in media
                         if str(m.get("objectKey") or "") not in removed_media]
            return self._update(conn, existing, room_key, fields, media, operator,
                                origin_device_id, now, expected_revision,
                                notify_scope, notify_user_token)

    def _merge_duplicate(self, conn, existing, room_key, fields, media,
                         operator, origin_device_id, now, notify_scope,
                         notify_user_token) -> dict[str, Any]:
        """同房号并发新增的默认合并：服务器已有值优先，本机只补空字段。

        这是“默认合并”而不是“本机覆盖”：两个账号都填了不同租金时，服务器
        已有租金保留；本机只在服务器字段为空/0 时补齐。媒体做并集，不删对方图。
        """
        merged: dict[str, Any] = {}
        for key in ("roomNo", "tower", "landlord", "layout", "price",
                    "password", "remark", "status"):
            server_val = existing[HouseStore._column(key)]
            local_val = fields[key]
            if server_val in ("", 0, None) and local_val not in ("", 0, None):
                merged[key] = local_val
            else:
                merged[key] = server_val
        current = self._media(conn, room_key)
        merged_media = list(current)
        seen = {str(m.get("objectKey") or "") for m in merged_media}
        for m in media:
            if not isinstance(m, dict):
                continue
            key = str(m.get("objectKey") or "")
            if not key or key in seen:
                continue
            merged_media.append(m)
            seen.add(key)
        doc = self._update(conn, existing, room_key, merged, merged_media,
                           operator, origin_device_id, now, None,
                           notify_scope, notify_user_token,
                           action="合并同房号新增")
        kept: list[str] = []
        filled: list[str] = []
        for key in ("roomNo", "tower", "landlord", "layout", "price",
                    "password", "remark", "status"):
            server_val = existing[HouseStore._column(key)]
            local_val = fields[key]
            if server_val == local_val:
                continue
            if server_val in ("", 0, None) and local_val not in ("", 0, None):
                filled.append(f"{FIELD_LABELS.get(key, key)}「{_display(key, local_val)}」")
            elif server_val not in ("", 0, None):
                kept.append(f"{FIELD_LABELS.get(key, key)}：服务器「{_display(key, server_val)}」"
                            f" / 本机「{_display(key, local_val)}」")
        doc["mergedDuplicate"] = True
        parts: list[str] = []
        if kept:
            parts.append("服务器保留：" + "；".join(kept[:3]))
        if filled:
            parts.append("本机补齐：" + "；".join(filled[:3]))
        doc["mergeSummary"] = ("同房号已有房源，图片视频已合并"
                               + ("；" + "；".join(parts) if parts else "，字段无差异"))
        return doc

    @staticmethod
    def _validate_fields(room_key: str, fields: dict[str, Any]) -> None:
        """入库前字段校验；越界/脏值直接拒绝，避免后台与 H5 展示脏数据。"""
        room_no = str(fields.get("roomNo") or "").strip()
        if not room_no:
            raise ValueError("roomNo required")
        if len(room_no) > 40:
            raise ValueError("roomNo too long")
        tower = int(fields.get("tower") or 0)
        if tower not in (1, 2):
            raise ValueError("tower must be 1 or 2")
        # 房号前缀与座号一致性：2- 开头必须是 2 座，1- 开头必须是 1 座；
        # 不带前缀的历史 key 保留原样，不强行改写。
        if room_key.startswith("2-") and tower != 2:
            raise ValueError("roomKey prefix 2- but tower != 2")
        if room_key.startswith("1-") and tower != 1:
            raise ValueError("roomKey prefix 1- but tower != 1")
        price = int(fields.get("price") or 0)
        if price < 0 or price > 200000:
            raise ValueError("price out of range")
        status = str(fields.get("status") or "")
        if status not in ("available", "rented"):
            raise ValueError("status must be available or rented")
        for key in ("landlord", "layout", "password", "remark"):
            if len(str(fields.get(key) or "")) > 500:
                raise ValueError(f"{key} too long")

    def _conflict_detail(self, conn, room_key: str, existing: sqlite3.Row,
                         key: str, base_val: Any, client_val: Any,
                         server_val: Any) -> dict[str, Any]:
        """字段冲突明细：带“谁改的、什么时候、改成什么”。

        历史迁移数据可能只有 field_changes 没有 operator/ts，此时回退到房源行的
        updated_by/updated_at，文案由客户端按“未知修改人”降级展示。
        """
        hist = conn.execute(
            "SELECT fc.old_value, fc.new_value, le.ts, le.operator "
            "FROM field_changes fc JOIN ledger_events le ON le.id=fc.event_id "
            "WHERE le.room_key=? AND fc.field=? ORDER BY le.seq DESC LIMIT 1",
            (room_key, key)).fetchone()
        if hist is not None:
            who = str(hist["operator"] or "")
            when = str(hist["ts"] or "")
            old_value = str(hist["old_value"] or "")
            new_value = str(hist["new_value"] or "")
        else:
            who = str(existing["updated_by"] or "")
            when = str(existing["updated_at"] or "")
            old_value = _display(key, base_val)
            new_value = _display(key, server_val)
        return {
            "field": key, "label": FIELD_LABELS.get(key, key),
            "base": _display(key, base_val),
            "client": _display(key, client_val),
            "server": _display(key, server_val),
            "serverOperator": who,
            "serverUpdatedAt": when,
            "serverOldValue": old_value,
            "serverNewValue": new_value,
            "serverRevision": int(existing["revision"]),
        }

    def _apply_changed_fields(self, conn, room_key: str, existing: sqlite3.Row,
                              client: dict[str, Any], changed: set[str],
                              base: dict[str, Any], force: bool = False) -> dict[str, Any]:
        """字段级写入：只覆盖 changed 中的字段，其余保留服务器当前值。

        base 是客户端编辑前的服务器快照。base 与服务器当前值一致 → 直接写；
        不一致 → 说明另一台设备已经改过，返回 FieldConflict（force=True 才覆盖）。
        """
        merged: dict[str, Any] = {}
        conflicts: list[dict[str, Any]] = []
        for key in ("roomNo", "tower", "landlord", "layout", "price",
                    "password", "remark", "status"):
            server_val = existing[HouseStore._column(key)]
            client_val = client[key]
            base_val = base.get(key, server_val)
            if key not in changed:
                merged[key] = server_val
                continue
            if force:
                merged[key] = client_val
                continue
            # 客户端新值与服务器当前值相同：无需冲突，按服务器值收敛。
            if client_val == server_val:
                merged[key] = server_val
                continue
            # base 与服务器当前值一致：本次修改基于最新值，直接写。
            if base_val == server_val:
                merged[key] = client_val
                continue
            # 客户端没有真正改这个字段（仍在 changed 清单里）：保留服务器值。
            if client_val == base_val:
                merged[key] = server_val
                continue
            conflicts.append(self._conflict_detail(
                conn, room_key, existing, key, base_val, client_val, server_val))
            merged[key] = server_val
        if conflicts:
            raise FieldConflict(room_key, conflicts)
        return merged

    def _merge_fields(self, conn, room_key: str, existing: sqlite3.Row,
                      client: dict[str, Any], base: dict[str, Any],
                      force: bool = False) -> dict[str, Any]:
        """三路字段级合并；同字段两边都改且不同时抛 FieldConflict。"""
        merged: dict[str, Any] = {}
        conflicts: list[dict[str, Any]] = []
        for key, client_val in client.items():
            server_val = existing[HouseStore._column(key)]
            base_val = base.get(key, server_val)
            if force:
                merged[key] = client_val
                continue
            # 客户端没改（新值等于 base）→ 保留服务器当前值，避免旧快照回滚
            if client_val == base_val:
                merged[key] = server_val
            # 服务器没改（当前等于 base）→ 接受客户端新值
            elif server_val == base_val or client_val == server_val:
                merged[key] = client_val
            else:
                conflicts.append(self._conflict_detail(
                    conn, room_key, existing, key, base_val, client_val, server_val))
                merged[key] = server_val
        if conflicts:
            raise FieldConflict(room_key, conflicts)
        return merged

    def _validate_media_refs(self, room_key: str, media: list[dict[str, Any]]) -> None:
        """只允许 houses/<roomKey>/<fileName>，拒绝越界引用；排序/类型也在任何 DML 前校验。"""
        prefix = f"houses/{ms.safe_room_key(room_key)}/"
        for idx, m in enumerate(media):
            if not isinstance(m, dict):
                continue
            kind = str(m.get("kind") or "image")
            if kind not in ("image", "video"):
                raise ValueError(f"invalid media kind: {kind}")
            raw_sort = m.get("sortOrder", idx)
            try:
                sort_order = int(raw_sort)
            except (TypeError, ValueError):
                raise ValueError(f"invalid media sortOrder: {raw_sort!r}")
            if sort_order < 0 or sort_order > 1_000_000:
                raise ValueError(f"invalid media sortOrder: {sort_order}")
            key = str(m.get("objectKey") or "")
            if not key:
                continue
            if not key.startswith(prefix):
                raise ValueError(f"media not in room directory: {key}")
            file_name = key[len(prefix):]
            if (not file_name or "/" in file_name
                    or file_name != ms.safe_file_name(file_name)):
                raise ValueError(f"invalid media file: {key}")
            if self.media.house_media_path(room_key, file_name) is None:
                raise ValueError(f"media file not found: {key}")

    def _merge_media(self, conn, room_key: str, client_media: list[dict[str, Any]],
                     base_media: list[str] | None,
                     explicit_removed: set[str],
                     base_revision: int | None = None,
                     house_uid: str = "") -> list[dict[str, Any]]:
        """媒体并集合并：服务器现有 ∪ 本次清单 − 显式删除 − 删除墓碑。

        baseMedia 缺失时按「客户端清单就是全部」处理（旧行为，不误删服务器媒体）；
        有 baseMedia 时，base 有、本次没有 = 客户端删除，即使没显式 removedMedia 也删。
        删除墓碑只屏蔽“本代房源、且删除发生在本机 base 之后”的媒体，
        防止 A 删图后 B 拿旧快照把图又并回来；新代房源的旧图墓碑不参与。
        """
        current = self._media(conn, room_key)
        desired = [m for m in client_media if isinstance(m, dict)]
        base_keys = {str(x) for x in (base_media or []) if str(x or "")}
        desired_keys = {str(m.get("objectKey") or "") for m in desired if m.get("objectKey")}
        removed = set(explicit_removed)
        if base_media is not None:
            removed |= (base_keys - desired_keys)
        if base_revision is not None and house_uid:
            for row in conn.execute(
                    "SELECT object_key FROM media_deletions "
                    "WHERE room_key=? AND house_uid=? AND deleted_revision>?",
                    (room_key, house_uid, int(base_revision))).fetchall():
                removed.add(str(row["object_key"] or ""))
        merged: list[dict[str, Any]] = []
        seen: set[str] = set()
        # 保留服务器顺序；客户端新增追加在后，避免两端顺序抖动导致 revision 空转
        for m in current:
            key = str(m.get("objectKey") or "")
            if key and key not in removed and key not in seen:
                merged.append({"objectKey": key, "fileName": m.get("fileName") or "",
                               "kind": m.get("kind") or "image",
                               "sortOrder": len(merged)})
                seen.add(key)
        for m in desired:
            key = str(m.get("objectKey") or "")
            if not key or key in removed or key in seen:
                continue
            merged.append({"objectKey": key, "fileName": str(m.get("fileName") or ""),
                           "kind": str(m.get("kind") or "image"),
                           "sortOrder": len(merged)})
            seen.add(key)
        return merged

    def import_house(self, payload: dict[str, Any],
                     ledger_events: list[dict[str, Any]] | None = None,
                     operator: str = "迁移") -> dict[str, Any]:
        """存量迁移专用落库。

        - 只落结构化数据 + 媒体引用；媒体实体已在服务器本地 houses/<房号>/；
        - 保留原始 updatedAt/updatedBy（ISO 字符串，由迁移侧换算），不套用当前时间；
        - 写历史账本（migrated=1），但**不写 outbox、不触发广播**，避免存量 229 套
          各推一条「新增房源」轰炸在线设备；
        - 幂等：重复运行不产生重复账本事件、不推进修订号；已存在的房保留原 revision。
        """
        room_key = str(payload.get("roomKey") or "").strip()
        if not room_key:
            raise ValueError("roomKey required")
        fields = {
            "roomNo": str(payload.get("roomNo") or room_key),
            "tower": int(payload.get("tower") or 1),
            "landlord": str(payload.get("landlord") or ""),
            "layout": str(payload.get("layout") or ""),
            "price": int(payload.get("price") or 0),
            "password": str(payload.get("password") or ""),
            "remark": str(payload.get("remark") or ""),
            "status": str(payload.get("status") or "available"),
        }
        media = payload.get("media") or []
        self._validate_media_refs(room_key, media)
        created_at = str(payload.get("createdAt") or "") or iso(now_local())
        updated_at = str(payload.get("updatedAt") or "") or created_at
        updated_by = str(payload.get("updatedBy") or operator)
        import_uid = str(payload.get("houseUid") or payload.get("house_uid") or "").strip()
        with self._lock, self._transaction():
            conn = self._conn
            existing = conn.execute(
                "SELECT * FROM houses WHERE room_key=?", (room_key,)).fetchone()
            if existing is None:
                top = self._top_revision(conn)
                new_rev = int(top) + 1
                if not import_uid:
                    import_uid = secrets.token_hex(16)
                conn.execute(
                    "INSERT INTO houses (room_key,house_uid,room_no,tower,landlord,layout,price,"
                    "password,remark,status,revision,is_deleted,created_at,updated_at,"
                    "updated_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)",
                    (room_key, import_uid, fields["roomNo"], fields["tower"], fields["landlord"],
                     fields["layout"], fields["price"], fields["password"],
                     fields["remark"], fields["status"], new_rev,
                     created_at, updated_at, updated_by))
            else:
                conn.execute(
                    "UPDATE houses SET room_no=?,tower=?,landlord=?,layout=?,price=?,"
                    "password=?,remark=?,status=?,updated_at=?,updated_by=? "
                    "WHERE room_key=?",
                    (fields["roomNo"], fields["tower"], fields["landlord"],
                     fields["layout"], fields["price"], fields["password"],
                     fields["remark"], fields["status"], updated_at, updated_by,
                     room_key))
            self._replace_media(conn, room_key, media)
            for ev in ledger_events or []:
                event_id = str(ev.get("id") or "")
                if not event_id:
                    continue
                already = conn.execute(
                    "SELECT 1 FROM ledger_events WHERE id=?",
                    (event_id,)).fetchone()
                if already:
                    continue  # 幂等：历史事件已在，字段变更一并跳过
                conn.execute(
                    "INSERT OR IGNORE INTO ledger_events "
                    "(id,room_key,ts,operator,action,detail,migrated) "
                    "VALUES (?,?,?,?,?,?,1)",
                    (event_id, room_key, str(ev.get("ts") or updated_at),
                     str(ev.get("operator") or updated_by),
                     str(ev.get("action") or ""), str(ev.get("detail") or "")))
                for ch in ev.get("fieldChanges") or []:
                    conn.execute(
                        "INSERT OR IGNORE INTO field_changes "
                        "(event_id,field,old_value,new_value) VALUES (?,?,?,?)",
                        (event_id, str(ch.get("field") or ""),
                         str(ch.get("oldValue") or ""), str(ch.get("newValue") or "")))
            conn.commit()
            return self.get_house(room_key)  # type: ignore[return-value]

    def _insert(self, conn, room_key, fields, media, operator,
                origin_device_id, now, notify_scope="all",
                notify_user_token="", house_uid: str = "") -> dict[str, Any]:
        self._validate_media_refs(room_key, media)
        media_changed = self._media_changed(conn, room_key, media)
        event_id = "ev_" + secrets.token_hex(10)
        # revision 为全局单调递增版本号（增量同步基准），新增取当前最大 +1
        top = self._top_revision(conn)
        new_rev = int(top) + 1
        uid = str(house_uid or "").strip() or secrets.token_hex(16)
        conn.execute("DELETE FROM house_tombstones WHERE room_key=?", (room_key,))
        # 新房代际与旧代际的媒体删除墓碑无关；清掉旧代际条目，避免同房号重录后越积越多。
        conn.execute("DELETE FROM media_deletions WHERE room_key=?", (room_key,))
        conn.execute(
            "INSERT INTO houses (room_key,house_uid,room_no,tower,landlord,layout,price,password,"
            "remark,status,revision,is_deleted,created_at,updated_at,updated_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,? ,0,?,?,?)",
            (room_key, uid, fields["roomNo"], fields["tower"], fields["landlord"],
             fields["layout"], fields["price"], fields["password"], fields["remark"],
             fields["status"], new_rev, iso(now), iso(now), operator))
        self._replace_media(conn, room_key, media)
        summary = self._change_summary([], media_changed)
        detail = "新建房源" + ("，" + summary if summary else "，无媒体")
        conn.execute(
            "INSERT INTO ledger_events (id,room_key,ts,operator,action,detail,migrated) "
            "VALUES (?,?,?,?,?,?,0)",
            (event_id, room_key, iso(now), operator, "新增房源", detail))
        title, body = self._compose_new(room_key, fields, operator, now)
        if summary:
            body += "；" + summary
        self._write_outbox(conn, event_id, room_key, "新增房源", operator,
                           title, body, {"fields": fields,
                                         "mediaChanged": media_changed,
                                         "changeSummary": "新增房源" + ("；" + summary if summary else ""),
                                         "notifyScope": notify_scope,
                                         "notifyUserToken": notify_user_token},
                           origin_device_id, now)
        conn.commit()
        return self.get_house(room_key)  # type: ignore[return-value]

    def _update(self, conn, existing, room_key, fields, media, operator,
                origin_device_id, now, expected_revision, notify_scope="all",
                notify_user_token="", action: str = "编辑保存",
                event_id: str = "", merge_event_id: str = "") -> dict[str, Any]:
        old_rev = int(existing["revision"])
        if expected_revision is not None and expected_revision != old_rev:
            raise RevisionConflict(room_key, expected_revision, old_rev)
        self._validate_media_refs(room_key, media)
        # 计算字段 diff
        old_values = {k: existing[self._column(k)] for k in fields}
        changes = []
        for key, new_val in fields.items():
            old_val = old_values[key]
            if old_val != new_val:
                changes.append((key, old_val, new_val))
        media_changed = self._media_changed(conn, room_key, media)
        if not changes and not media_changed:
            # 无实质变化：不产生事件、不推进修订号
            return self.get_house(room_key)  # type: ignore[return-value]
        # v1.2：只改状态时，账本动作直接记为「切换状态」，不再让客户端额外预写一条
        # 同名事件（否则同一动作会出现「切换状态」+「编辑保存」两条重复记录）。
        if action == "编辑保存" and changes and not media_changed:
            changed_keys = {c[0] for c in changes}
            if changed_keys == {"status"}:
                action = "切换状态"
        # 纯媒体新增/删除时，账本动作直接写「新增图片/视频」「删除图片/视频」，
        # 不再泛化成「编辑保存」；有字段变化时仍以「编辑保存」为准，明细写清媒体类型。
        if action == "编辑保存" and not changes and media_changed:
            added = int(media_changed.get("added") or 0)
            removed = int(media_changed.get("removed") or 0)
            if added and not removed:
                images = int(media_changed.get("addedImages") or 0)
                videos = int(media_changed.get("addedVideos") or 0)
                action = "新增媒体" if images and videos else ("新增图片" if images else "新增视频")
            elif removed and not added:
                images = int(media_changed.get("removedImages") or 0)
                videos = int(media_changed.get("removedVideos") or 0)
                action = "删除媒体" if images and videos else ("删除图片" if images else "删除视频")
            else:
                action = "修改媒体"
        event_id = event_id or "ev_" + secrets.token_hex(10)
        new_rev = self._top_revision(conn) + 1
        conn.execute(
            "UPDATE houses SET room_no=?,tower=?,landlord=?,layout=?,price=?,"
            "password=?,remark=?,status=?,revision=?,updated_at=?,updated_by=? "
            "WHERE room_key=?",
            (fields["roomNo"], fields["tower"], fields["landlord"], fields["layout"],
             fields["price"], fields["password"], fields["remark"], fields["status"],
             new_rev, iso(now), operator, room_key))
        self._replace_media(conn, room_key, media)
        summary = self._change_summary(changes, media_changed)
        if merge_event_id:
            # 旧客户端把一次“删 7 个媒体”拆成 7 次单文件请求：房源 revision 照常逐次推进，
            # 但账本不新增行，稍后由调用方把同一条账本/outbox 的明细累加。
            event_id = merge_event_id
        else:
            conn.execute(
                "INSERT INTO ledger_events (id,room_key,ts,operator,action,detail,migrated) "
                "VALUES (?,?,?,?,?,?,0)",
                (event_id, room_key, iso(now), operator, action, summary))
        for key, old_val, new_val in changes:
            old_display = _display(key, old_val)
            new_display = _display(key, new_val)
            conn.execute(
                "INSERT INTO field_changes (event_id,field,old_value,new_value) "
                "VALUES (?,?,?,?)",
                (event_id, key, old_display, new_display))
        # 字段级审计独立于账本保留：硬删房源后 ledger_events 会清掉，
        # house_audit_log 仍可用于追查“谁在什么时候把哪个字段改成了什么”。
        # 批量写入，避免一次 8 字段编辑产生 8 条 INSERT 往返。
        audit_rows = [
            (event_id, room_key, key, _display(key, old_val),
             _display(key, new_val), operator, iso(now), origin_device_id)
            for key, old_val, new_val in changes
        ]
        if audit_rows:
            conn.executemany(
                "INSERT INTO house_audit_log (event_id,room_key,field,old_value,"
                "new_value,operator,ts,origin_device_id) VALUES (?,?,?,?,?,?,?,?)",
                audit_rows)
        title, body = self._compose_update(room_key, changes, media_changed,
                                          operator, now)
        data = {"fieldChanges": [{"field": k, "oldValue": _display(k, o),
                                   "newValue": _display(k, n)} for k, o, n in changes],
                "mediaChanged": media_changed,
                "changeSummary": summary,
                "notifyScope": notify_scope,
                "notifyUserToken": notify_user_token}
        # b82：静默写入不产生推送事件，也不占用 outbox；账本和审计照常保留。
        if notify_scope != "none" and not merge_event_id:
            self._write_outbox(conn, event_id, room_key, action, operator, title, body,
                               data, origin_device_id, now)
        conn.commit()
        return self.get_house(room_key)  # type: ignore[return-value]

    @staticmethod
    def _column(field_key: str) -> str:
        return {"roomNo": "room_no", "tower": "tower", "landlord": "landlord",
                "layout": "layout", "price": "price", "password": "password",
                "remark": "remark", "status": "status"}[field_key]

    # ------------------------------------------------------------------
    # 软删除 / 恢复
    # ------------------------------------------------------------------
    def set_deleted(self, room_key: str, deleted: bool, operator: str,
                    origin_device_id: str = "", notify_scope: str = "all",
                    notify_user_token: str = "",
                    expected_house_uid: str = "",
                    expected_revision: int | None = None) -> dict[str, Any]:
        with self._lock, self._transaction():
            conn = self._conn
            existing = conn.execute(
                "SELECT * FROM houses WHERE room_key=?", (room_key,)).fetchone()
            if existing is None:
                raise HouseNotFound(room_key)
            self._check_generation(room_key, existing, expected_house_uid,
                                   expected_revision)
            already = bool(existing["is_deleted"])
            if already == deleted:
                return self.get_house(room_key)  # type: ignore[return-value]
            now = now_local()
            event_id = "ev_" + secrets.token_hex(10)
            new_rev = self._top_revision(conn) + 1
            action = "删除房源" if deleted else "恢复房源"
            deleted_at = iso(now) if deleted else None
            conn.execute(
                "UPDATE houses SET is_deleted=?, deleted_at=?, revision=?, "
                "updated_at=?, updated_by=? WHERE room_key=?",
                (1 if deleted else 0, deleted_at, new_rev, iso(now), operator, room_key))
            conn.execute(
                "INSERT INTO ledger_events (id,room_key,ts,operator,action,detail,migrated)"
                " VALUES (?,?,?,?,?,?,0)",
                (event_id, room_key, iso(now), operator, action, ""))
            title = f"房源{('删除' if deleted else '恢复')} · {room_key}"
            body = f"{operator} {action}（{human_time(now)}）"
            self._write_outbox(conn, event_id, room_key, action, operator, title, body,
                               {"deleted": deleted,
                                "changeSummary": action,
                                "notifyScope": notify_scope,
                                "notifyUserToken": notify_user_token},
                               origin_device_id, now)
            conn.commit()
            return self.get_house(room_key)  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # 物理删除（硬删，不进回收站）
    # ------------------------------------------------------------------
    def hard_delete(self, room_key: str, operator: str,
                    origin_device_id: str = "", notify_scope: str = "all",
                    notify_user_token: str = "",
                    expected_house_uid: str = "",
                    expected_revision: int | None = None,
                    force: bool = False) -> dict[str, Any]:
        """彻底删除房源：级联清掉账本事件、字段变更、媒体引用/哈希、审计、
        分享记录与访问统计、房源行和媒体目录；outbox 仍写一条删除事件，
        供其他接入设备同步本地删除。删房后重录同一房号视为全新房源。"""
        with self._lock, self._transaction():
            conn = self._conn
            existing = conn.execute(
                "SELECT * FROM houses WHERE room_key=?", (room_key,)).fetchone()
            if existing is None:
                # 删除幂等：另一台设备已经删掉时，本次删除按成功处理，
                # 客户端照常清本地，不会因 500 留在“删不掉”的状态。
                return {"ok": True, "roomKey": room_key, "hardDelete": True,
                        "alreadyDeleted": True}
            self._check_generation(room_key, existing, expected_house_uid,
                                   None if force else expected_revision)
            existing_uid = str(existing["house_uid"] or "")
            now = now_local()
            delete_rev = self._top_revision(conn) + 1
            conn.execute(
                "INSERT OR REPLACE INTO house_tombstones "
                "(room_key,house_uid,deleted_revision,deleted_at,reason,moved_to) "
                "VALUES (?,?,?,?,?,?)",
                (room_key, existing_uid, delete_rev, iso(now), "delete", ""))
            event_id = "ev_" + secrets.token_hex(10)
            action = "删除房源"
            title = f"房源删除 · {room_key}"
            body = f"{operator} 彻底删除房源（{human_time(now)}）"
            # 级联清理：字段变更 → 账本事件 → 媒体引用 → 房源行
            led = conn.execute(
                "SELECT id FROM ledger_events WHERE room_key=?", (room_key,)).fetchall()
            for r in led:
                conn.execute("DELETE FROM field_changes WHERE event_id=?", (r["id"],))
            conn.execute("DELETE FROM ledger_events WHERE room_key=?", (room_key,))
            conn.execute("DELETE FROM media_refs WHERE room_key=?", (room_key,))
            conn.execute("DELETE FROM media_hashes WHERE room_key=?", (room_key,))
            # 只清本代房源的媒体删除墓碑；别误删同房号下一代刚写入的墓碑。
            conn.execute("DELETE FROM media_deletions WHERE room_key=? AND house_uid=?",
                         (room_key, existing_uid))
            # 审计、分享记录与访问统计也一并清掉：删房后重录是全新房源，
            # 不能把旧房的分享/访问/审计痕迹挂到新记录上。
            conn.execute("DELETE FROM house_audit_log WHERE room_key=?", (room_key,))
            conn.execute("DELETE FROM share_visits WHERE room_key=?", (room_key,))
            # 单房分享整条删；合集/公开选房只从 room_keys 里摘掉这套房，
            # 摘空后整条记录删掉，避免已删房号继续挂在历史分享里。
            share_rows = conn.execute(
                "SELECT id,room_key,room_keys FROM share_records "
                "WHERE room_key=? OR room_keys LIKE ?",
                (room_key, f'%"{room_key}"%')).fetchall()
            for sr in share_rows:
                sid = int(sr["id"])
                if str(sr["room_key"] or "") == room_key:
                    conn.execute("DELETE FROM share_assets WHERE share_id=?", (sid,))
                    conn.execute("DELETE FROM share_visits WHERE share_id=?", (sid,))
                    conn.execute("DELETE FROM share_records WHERE id=?", (sid,))
                    continue
                try:
                    keys = [str(k) for k in (json.loads(sr["room_keys"] or "[]") or [])]
                except Exception:
                    keys = []
                if room_key not in keys:
                    continue
                conn.execute("DELETE FROM share_visits WHERE share_id=? AND room_key=?",
                             (sid, room_key))
                remaining = [k for k in keys if k != room_key]
                conn.execute("DELETE FROM share_assets WHERE share_id=?", (sid,))
                if remaining:
                    conn.execute(
                        "UPDATE share_records SET room_keys=? WHERE id=?",
                        (json.dumps(remaining, ensure_ascii=False), sid))
                else:
                    conn.execute("DELETE FROM share_visits WHERE share_id=?", (sid,))
                    conn.execute("DELETE FROM share_records WHERE id=?", (sid,))
            deleted_fields = {
                "roomNo": existing["room_no"], "tower": int(existing["tower"]),
                "landlord": existing["landlord"], "layout": existing["layout"],
                "price": int(existing["price"]), "password": existing["password"],
                "remark": existing["remark"], "status": existing["status"],
            }
            conn.execute("DELETE FROM houses WHERE room_key=?", (room_key,))
            self._write_outbox(conn, event_id, room_key, action, operator, title, body,
                               {"deleted": True, "hardDelete": True,
                                "fields": deleted_fields,
                                "changeSummary": "彻底删除房源",
                                "notifyScope": notify_scope,
                                "notifyUserToken": notify_user_token},
                               origin_device_id, now, fields=deleted_fields)
            # 先提交数据库，再删磁盘：提交失败时房源与媒体都还在，不会出现
            # “房源已删、媒体文件也没了、事务却回滚”的半截状态。删盘失败只留孤儿。
            conn.commit()
            try:
                self.media.delete_house_dir(room_key)
            except Exception:
                pass
            return {"ok": True, "roomKey": room_key, "hardDelete": True}

    def prune_history(self, outbox_days: int = 30, ops_days: int = 180,
                      audit_days: int = 365, visit_days: int = 365) -> dict[str, int]:
        """清理只增不删的历史表：已发送 outbox、旧运维日志、旧审计/访问。

        pending outbox 永远不动；账本 ledger_events 与房源审计分开保留，
        删房时已单独全量级联删除。返回各表清理行数。
        """
        import datetime as dt
        now = now_local()
        cut = lambda days: iso(now - dt.timedelta(days=int(days)))
        removed: dict[str, int] = {}
        with self._lock:
            for table, sql, cutoff in (
                ("outbox", "DELETE FROM outbox WHERE status IN ('sent','skipped') AND created_at<?", cut(outbox_days)),
                ("ops", "DELETE FROM ops WHERE ts<?", cut(ops_days)),
                ("house_audit_log", "DELETE FROM house_audit_log WHERE ts<?", cut(audit_days)),
                ("share_visits", "DELETE FROM share_visits WHERE ts<?", cut(visit_days)),
            ):
                cur = self._conn.execute(sql, (cutoff,))
                removed[table] = int(cur.rowcount or 0)
            self._conn.commit()
        return removed

    # ------------------------------------------------------------------
    # 媒体
    # ------------------------------------------------------------------
    def move_house(self, old_room_key: str, payload: dict[str, Any], operator: str,
                   origin_device_id: str = "", force: bool = False,
                   expected_revision: int | None = None,
                   notify_scope: str = "all",
                   notify_user_token: str = "",
                   expected_house_uid: str = "") -> dict[str, Any]:
        """原子改房号：同一房源行换 key，历史/媒体/哈希一起迁移，不新建再删旧。

        文件系统先复制到新目录，数据库事务提交成功后再删旧目录；任一步失败都
        保留旧房源旧目录，不会留下“服务器有新记录、旧记录还在”的僵尸房源。
        """
        old_key = str(old_room_key or "").strip()
        new_key = str(payload.get("roomKey") or "").strip()
        if not old_key or not new_key:
            raise ValueError("roomKey required")
        if old_key == new_key:
            raise ValueError("new roomKey must differ from old")
        fields = {
            "roomNo": str(payload.get("roomNo") or new_key),
            "tower": int(payload.get("tower") or 1),
            "landlord": str(payload.get("landlord") or ""),
            "layout": str(payload.get("layout") or ""),
            "price": int(payload.get("price") or 0),
            "password": str(payload.get("password") or ""),
            "remark": str(payload.get("remark") or ""),
            "status": str(payload.get("status") or "available"),
        }
        self._validate_fields(new_key, fields)
        media = payload.get("media") or []
        base = payload.get("base") if isinstance(payload.get("base"), dict) else None
        changed_fields = payload.get("changed")
        changed_set: set[str] | None = None
        if isinstance(changed_fields, list):
            allowed = {"roomNo", "tower", "landlord", "layout", "price",
                       "password", "remark", "status"}
            changed_set = {str(x) for x in changed_fields if str(x) in allowed}
        base_media = payload.get("baseMedia") if isinstance(payload.get("baseMedia"), list) else None
        base_revision: int | None = None
        if isinstance(payload.get("baseRevision"), int):
            base_revision = int(payload["baseRevision"])
        elif base is not None and isinstance(base.get("revision"), int):
            base_revision = int(base["revision"])
        removed_media = {
            str(x) for x in (payload.get("removedMedia") or []) if str(x or "")
        }
        with self._lock:
            conn = self._conn
            existing = conn.execute(
                "SELECT * FROM houses WHERE room_key=?", (old_key,)).fetchone()
            if existing is None:
                raise HouseNotFound(old_key)
            if bool(existing["is_deleted"]):
                raise ValueError("cannot rename a deleted house")
            self._check_generation(old_key, existing, expected_house_uid,
                                   expected_revision)
            existing_uid = str(existing["house_uid"] or "")
            target = conn.execute(
                "SELECT * FROM houses WHERE room_key=?", (new_key,)).fetchone()
            if target is not None:
                raise DuplicateHouse(new_key, self._row_to_dict(target))
            if base is not None and changed_set is not None:
                fields = self._apply_changed_fields(
                    conn, old_key, existing, fields, changed_set, base, force)
            elif base is not None:
                fields = self._merge_fields(
                    conn, old_key, existing, fields, base, force)
            merged_media = self._merge_media(
                conn, old_key, media, base_media, removed_media,
                base_revision=base_revision, house_uid=existing_uid)
            # 改号前媒体引用只认旧房号的 houses/ 目录。
            media_for_move: list[dict[str, Any]] = []
            old_prefix = f"houses/{ms.safe_room_key(old_key)}/"
            for m in merged_media:
                key = str(m.get("objectKey") or "")
                if not key.startswith(old_prefix):
                    raise ValueError(f"media not in old room directory: {key}")
                fn = key[len(old_prefix):]
                if (not fn or "/" in fn
                        or self.media.house_media_path(old_key, fn) is None):
                    raise ValueError(f"media file not found: {key}")
                media_for_move.append(m)
            merged_media = media_for_move
            try:
                self.media.copy_house_dir(old_key, new_key)
            except ValueError:
                raise
            now = now_local()
            event_id = "ev_" + secrets.token_hex(10)
            try:
                old_rev = int(existing["revision"])
                new_rev = self._top_revision(conn) + 1
                # 1) 房号主键换名（同一行，修订号 +1）
                conn.execute(
                    "UPDATE houses SET room_key=?,room_no=?,tower=?,landlord=?,layout=?,"
                    "price=?,password=?,remark=?,status=?,revision=?,updated_at=?,updated_by=? "
                    "WHERE room_key=?",
                    (new_key, fields["roomNo"], fields["tower"], fields["landlord"],
                     fields["layout"], fields["price"], fields["password"],
                     fields["remark"], fields["status"], new_rev, iso(now), operator,
                     old_key))
                # 2) 账本/outbox 的 room_key 一并迁到新 key，历史不丢
                conn.execute("UPDATE ledger_events SET room_key=? WHERE room_key=?",
                             (new_key, old_key))
                conn.execute("UPDATE outbox SET room_key=? WHERE room_key=?",
                             (new_key, old_key))
                conn.execute("UPDATE media_hashes SET room_key=? WHERE room_key=?",
                             (new_key, old_key))
                # 字段审计历史跟随房号走；否则改号后按新房号查不到改号前的审计
                conn.execute("UPDATE house_audit_log SET room_key=? WHERE room_key=?",
                             (new_key, old_key))
                for h in conn.execute(
                        "SELECT id,file_name FROM media_hashes WHERE room_key=?",
                        (new_key,)).fetchall():
                    conn.execute(
                        "UPDATE media_hashes SET object_key=? WHERE id=?",
                        (f"houses/{ms.safe_room_key(new_key)}/{h['file_name']}",
                         h["id"]))
                # 3) 媒体引用改写 objectKey 前缀；file_name/kind/sort 保持不变
                conn.execute("DELETE FROM media_refs WHERE room_key=?", (old_key,))
                for idx, m in enumerate(merged_media):
                    old_obj = str(m.get("objectKey") or "")
                    fn = old_obj.rsplit("/", 1)[-1]
                    new_obj = f"houses/{ms.safe_room_key(new_key)}/{fn}"
                    conn.execute(
                        "INSERT INTO media_refs (room_key,object_key,file_name,kind,sort_order) "
                        "VALUES (?,?,?,?,?)",
                        (new_key, new_obj, fn, str(m.get("kind") or "image"), idx))
                # 3.6) 改号后旧分享主动失效（用户 2026-12-01 拍板）：
                # 单房分享整条撤销，旧 token / 旧名片地址统一 410；
                # 合集分享只摘掉旧房号，其他房源继续可用；摘空则整条撤销。
                share_rows = conn.execute(
                    "SELECT id,room_key,room_keys,kind FROM share_records "
                    "WHERE room_key=? OR room_keys LIKE ?",
                    (old_key, f'%"{old_key}"%')).fetchall()
                for sr in share_rows:
                    sid = int(sr["id"])
                    if str(sr["kind"] or "single") == "single":
                        conn.execute(
                            "UPDATE share_records SET revoked=1 WHERE id=?", (sid,))
                        conn.execute("DELETE FROM share_assets WHERE share_id=?", (sid,))
                        continue
                    try:
                        keys = [str(k) for k in (json.loads(sr["room_keys"] or "[]") or [])]
                    except Exception:
                        keys = []
                    remaining = [k for k in keys if k != old_key]
                    conn.execute("DELETE FROM share_visits WHERE share_id=? AND room_key=?",
                                 (sid, old_key))
                    if remaining:
                        conn.execute(
                            "UPDATE share_records SET room_keys=? WHERE id=?",
                            (json.dumps(remaining, ensure_ascii=False), sid))
                    else:
                        conn.execute(
                            "UPDATE share_records SET revoked=1, room_keys='[]' WHERE id=?",
                            (sid,))
                        conn.execute("DELETE FROM share_assets WHERE share_id=?", (sid,))
                # 3.5) 旧房号墓碑：增量同步必须收到“旧号已删除”，否则客户端
                # 会一直保留旧房号，形成僵尸。墓碑与新房源同修订号。
                conn.execute(
                    "INSERT OR REPLACE INTO house_tombstones "
                    "(room_key,house_uid,deleted_revision,deleted_at,reason,moved_to) "
                    "VALUES (?,?,?,?,?,?)",
                    (old_key, existing_uid, new_rev, iso(now), "rename", new_key))
                conn.execute("DELETE FROM house_tombstones WHERE room_key=?", (new_key,))
                # 4) 字段 diff + 审计 + 账本事件
                old_values = {
                    "roomNo": existing["room_no"], "tower": int(existing["tower"]),
                    "landlord": existing["landlord"], "layout": existing["layout"],
                    "price": int(existing["price"]), "password": existing["password"],
                    "remark": existing["remark"], "status": existing["status"],
                }
                changes = []
                for key, new_val in fields.items():
                    if old_values[key] != new_val:
                        changes.append((key, old_values[key], new_val))
                # 房号主键本身也计入审计（即使 roomNo 字段恰好没变）
                changes.append(("roomKey", old_key, new_key))
                conn.execute(
                    "INSERT INTO ledger_events (id,room_key,ts,operator,action,detail,migrated) "
                    "VALUES (?,?,?,?,?,?,0)",
                    (event_id, new_key, iso(now), operator, "修改房号",
                     f"{old_key} → {new_key}"))
                for key, old_val, new_val in changes:
                    old_display = _display(key, old_val) if key != "roomKey" else str(old_val)
                    new_display = _display(key, new_val) if key != "roomKey" else str(new_val)
                    conn.execute(
                        "INSERT INTO field_changes (event_id,field,old_value,new_value) "
                        "VALUES (?,?,?,?)",
                        (event_id, key, old_display, new_display))
                    conn.execute(
                        "INSERT INTO house_audit_log (event_id,room_key,field,old_value,"
                        "new_value,operator,ts,origin_device_id) VALUES (?,?,?,?,?,?,?,?)",
                        (event_id, new_key, key, old_display, new_display,
                         operator, iso(now), origin_device_id))
                title = f"房源改号 · {old_key} → {new_key}"
                body = f"{operator} 将 {old_key} 改为 {new_key}（{human_time(now)}）"
                data = {"renamedFrom": old_key, "renamedTo": new_key,
                        "fieldChanges": [{"field": k, "oldValue": (
                            _display(k, o) if k != "roomKey" else str(o)),
                            "newValue": (_display(k, n) if k != "roomKey" else str(n))}
                            for k, o, n in changes],
                        "mediaChanged": True,
                        "changeSummary": f"{old_key} → {new_key}",
                        "notifyScope": notify_scope,
                        "notifyUserToken": notify_user_token}
                self._write_outbox(conn, event_id, new_key, "修改房号", operator,
                                   title, body, data, origin_device_id, now)
                conn.commit()
            except Exception:
                conn.rollback()
                # 数据库未提交：删掉刚复制的新目录，旧目录/旧房源完全不动
                try:
                    self.media.delete_house_dir(new_key)
                except Exception:
                    pass
                raise
            # 5) 提交成功后再删旧目录；失败只留孤儿，不影响房源
            try:
                self.media.delete_house_dir(old_key)
            except Exception:
                pass
            return self.get_house(new_key)  # type: ignore[return-value]

    def save_media_upload(self, room_key: str, file_name: str, src, length: int,
                          kind: str = "image", sha256: str = "",
                          allow_unknown_ext: bool = True,
                          expected_house_uid: str = "") -> dict[str, Any]:
        """上传并登记媒体哈希：同房源同内容幂等去重，返回既有引用。

        上传仍会完整接收 body（保证 HTTP keep-alive 正常），但落盘后会比对
        media_hashes；命中同房源同 SHA-256 时删除本次临时落盘文件，返回旧引用。
        """
        outcome = self.media.save_house_media_stream_hashed(
            room_key, file_name, src, length,
            allow_unknown_ext=allow_unknown_ext, kind=kind,
            expected_sha256=sha256)
        actual = str(outcome["sha256"])
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM houses WHERE room_key=?", (room_key,)).fetchone()
            if existing is not None:
                self._check_generation(room_key, existing, expected_house_uid)
            row = self._conn.execute(
                "SELECT file_name, object_key FROM media_hashes "
                "WHERE room_key=? AND sha256=?", (room_key, actual)).fetchone()
            if row is not None:
                existing_name = str(row["file_name"])
                if self.media.house_path(room_key, existing_name).is_file():
                    try:
                        self.media.delete_house_media(room_key, str(outcome["fileName"]))
                    except OSError:
                        pass
                    return {"objectKey": str(row["object_key"]), "fileName": existing_name,
                            "sha256": actual, "size": int(outcome["size"]),
                            "deduplicated": True}
                self._conn.execute(
                    "DELETE FROM media_hashes WHERE room_key=? AND sha256=?",
                    (room_key, actual))
            self._conn.execute(
                "INSERT INTO media_hashes (room_key,sha256,file_name,object_key,size,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (room_key, actual, outcome["fileName"], outcome["objectKey"],
                 int(outcome["size"]), iso(now_local())))
            self._conn.commit()
        return {**outcome, "deduplicated": False}

    @staticmethod
    def _delete_detail_counts(action: str, detail: str) -> tuple[int, int]:
        """从账本/日志动作与明细里还原“图片/视频各删了几个”。"""
        import re
        images = 0
        videos = 0
        m = re.search(r"图片\s*(\d+)\s*个", str(detail or ""))
        if m:
            images = int(m.group(1))
        m = re.search(r"视频\s*(\d+)\s*个", str(detail or ""))
        if m:
            videos = int(m.group(1))
        if not images and not videos:
            images = 1 if "图片" in str(action or "") else 0
            videos = 1 if "视频" in str(action or "") else 0
        return images, videos

    def _delete_merge_target(self, conn, room_key: str, operator: str,
                             now, action_id: str = "",
                             window_seconds: float = 2.0) -> dict[str, Any] | None:
        """找 2 秒内同一个操作者、同一套房的上一批删除事件。

        旧客户端没有 actionId，会把“一次删除 7 个文件”拆成 7 次单文件 DELETE；
        按 roomKey+operator+2 秒窗口归并，让账本/outbox/操作日志只留一条。
        间隔较长的正常单次删除不会命中，仍各自独立。
        """
        if action_id:
            # 新客户端带了明确 actionId：只认这一条；找不到就是新动作，
            # 不能回落到时间窗口，否则会把“上一动作”的删除并进来。
            row = conn.execute(
                "SELECT id,ts,action,detail FROM ledger_events WHERE id=? AND room_key=?",
                (action_id, room_key)).fetchone()
            if row is not None and str(row["action"] or "").startswith("删除"):
                return {"id": row["id"], "action": row["action"], "detail": row["detail"]}
            return None
        rows = conn.execute(
            "SELECT id,ts,action,detail FROM ledger_events WHERE room_key=? AND operator=? "
            "AND action IN ('删除图片','删除视频','删除媒体') ORDER BY rowid DESC LIMIT 6",
            (room_key, operator)).fetchall()
        for row in rows:
            try:
                ts = datetime.fromisoformat(str(row["ts"]).replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone(timedelta(hours=8)))
                delta = abs((now - ts).total_seconds())
            except (TypeError, ValueError):
                continue
            if delta <= float(window_seconds):
                return {"id": row["id"], "action": row["action"], "detail": row["detail"]}
        return None

    def delete_media_refs_and_files(self, room_key: str, file_names: list[str],
                                    house_uid: str = "",
                                    expected_revision: int | None = None,
                                    operator: str = "未知用户",
                                    origin_device_id: str = "",
                                    action_id: str = "") -> dict[str, Any]:
        """一次动作批量删除媒体：只推进一次 revision、只写一条账本/outbox/操作日志。

        旧客户端仍可走单文件接口；新客户端把本次删除的所有文件一次提交，
        避免 N 个文件产生 N 条「删除媒体 1 项」通知。删除是幂等的：
        文件已不存在、引用已不在时不会产生新事件。
        """
        names: list[str] = []
        seen_names: set[str] = set()
        for raw in file_names or []:
            name = self.media.safe_file_name(str(raw or ""))
            if name and name not in seen_names:
                seen_names.add(name)
                names.append(name)
        if not names:
            return {"ok": True, "deleted": [], "removed": 0, "revision": None,
                    "action": "", "summary": ""}

        removed_targets: list[dict[str, Any]] = []
        action = ""
        summary = ""
        revision: int | None = None
        log_event_id = ""
        merged = False
        action_id = str(action_id or "").strip()[:120]
        with self._lock, self._transaction():
            conn = self._conn
            existing = conn.execute(
                "SELECT * FROM houses WHERE room_key=?", (room_key,)).fetchone()
            if existing is not None:
                self._check_generation(room_key, existing, house_uid,
                                       expected_revision)
                current = self._media(conn, room_key)
                by_name = {str(m.get("fileName") or ""): m for m in current}
                removed_targets = [by_name[n] for n in names if n in by_name]
                if removed_targets:
                    removed_keys = {str(m.get("objectKey") or "")
                                    for m in removed_targets}
                    remaining = [m for m in current
                                 if str(m.get("objectKey") or "") not in removed_keys]
                    fields = {k: existing[self._column(k)] for k in
                              ("roomNo", "tower", "landlord", "layout", "price",
                               "password", "remark", "status")}
                    images = sum(1 for m in removed_targets
                                 if str(m.get("kind") or "image") != "video")
                    videos = sum(1 for m in removed_targets
                                 if str(m.get("kind") or "image") == "video")
                    now = now_local()
                    merge = self._delete_merge_target(
                        conn, room_key, operator, now, action_id=action_id)
                    if merge:
                        merged = True
                        prev_images, prev_videos = self._delete_detail_counts(
                            merge["action"], merge["detail"])
                        total_images = prev_images + images
                        total_videos = prev_videos + videos
                        action = ("删除媒体" if total_images and total_videos
                                  else ("删除图片" if total_images else "删除视频"))
                        summary = "；".join([
                            f"删除图片 {total_images} 个" if total_images else "",
                            f"删除视频 {total_videos} 个" if total_videos else "",
                        ]).strip("；")
                        media_changed = {
                            "added": 0, "removed": total_images + total_videos,
                            "addedImages": 0, "addedVideos": 0,
                            "removedImages": total_images,
                            "removedVideos": total_videos,
                        }
                        doc = self._update(
                            conn, existing, room_key, fields, remaining, operator,
                            origin_device_id, now, None, action=action,
                            merge_event_id=str(merge["id"]))
                        log_event_id = str(merge["id"])
                        # 账本、outbox 合并到同一行：一次动作只留一条记录、一条通知。
                        conn.execute(
                            "UPDATE ledger_events SET action=?,detail=? WHERE id=?",
                            (action, summary, log_event_id))
                        outbox = conn.execute(
                            "SELECT id,status,data FROM outbox WHERE event_id=? "
                            "ORDER BY id DESC LIMIT 1", (log_event_id,)).fetchone()
                        if outbox is not None and str(outbox["status"]) == "pending":
                            title, body = self._compose_update(
                                room_key, [], media_changed, operator, now)
                            try:
                                payload = json.loads(outbox["data"] or "{}")
                            except (TypeError, ValueError):
                                payload = {}
                            if not isinstance(payload, dict):
                                payload = {}
                            payload.update({"fieldChanges": [],
                                            "mediaChanged": media_changed,
                                            "changeSummary": summary})
                            conn.execute(
                                "UPDATE outbox SET action=?,body=?,data=? WHERE id=?",
                                (action, body, json.dumps(payload, ensure_ascii=False),
                                 int(outbox["id"])))
                    else:
                        action = ("删除媒体" if images and videos
                                  else ("删除图片" if images else "删除视频"))
                        log_event_id = action_id or ("ev_" + secrets.token_hex(10))
                        doc = self._update(
                            conn, existing, room_key, fields, remaining, operator,
                            origin_device_id, now, None, action=action,
                            event_id=log_event_id)
                    revision = int(doc["revision"]) if doc else None
                    uid = str(existing["house_uid"] or "")
                    now_iso = iso(now)
                    for m in removed_targets:
                        object_key = str(m.get("objectKey") or "")
                        conn.execute(
                            "INSERT INTO media_deletions "
                            "(room_key,object_key,house_uid,deleted_revision,deleted_at,deleted_by) "
                            "VALUES (?,?,?,?,?,?) ON CONFLICT(room_key,object_key) DO UPDATE SET "
                            "house_uid=excluded.house_uid, deleted_revision=excluded.deleted_revision, "
                            "deleted_at=excluded.deleted_at, deleted_by=excluded.deleted_by",
                            (room_key, object_key, uid, revision, now_iso, operator))
                        conn.execute(
                            "DELETE FROM media_hashes WHERE room_key=? AND (file_name=? OR object_key=?)",
                            (room_key, str(m.get("fileName") or ""), object_key))
                    conn.commit()
                    if not merged:
                        summary = self._change_summary([], {
                            "added": 0, "removed": len(removed_targets),
                            "addedImages": 0, "addedVideos": 0,
                            "removedImages": images, "removedVideos": videos,
                        })

        # DB 已经不再引用这些文件；删盘失败只会留下孤儿，由孤儿清理兜底。
        for name in names:
            try:
                self.media.delete_house_media(room_key, name)
            except OSError:
                pass
        if removed_targets:
            self.append_op("房源", action, "成功", summary, room_key, operator,
                           event_id=log_event_id)
        return {"ok": True, "deleted": names, "removed": len(removed_targets),
                "revision": revision, "action": action, "summary": summary}

    def delete_media_ref_and_file(self, room_key: str, file_name: str,
                                  house_uid: str = "",
                                  expected_revision: int | None = None,
                                  operator: str = "未知用户",
                                  origin_device_id: str = "",
                                  action_id: str = "") -> bool:
        """单文件删除兼容入口；内部走批量接口，保证账本/日志口径一致。"""
        result = self.delete_media_refs_and_files(
            room_key, [file_name], house_uid=house_uid,
            expected_revision=expected_revision, operator=operator,
            origin_device_id=origin_device_id, action_id=action_id)
        return bool(result.get("ok"))

    def _replace_media(self, conn, room_key: str, media: list[dict[str, Any]]) -> None:
        # 落库前只认 houses/<roomKey>/<file>；排序值先转换校验，绝不能删完旧引用才报错。
        self._validate_media_refs(room_key, media)
        normalized: list[tuple[dict[str, Any], int]] = []
        for idx, m in enumerate(media):
            normalized.append((m, int(m.get("sortOrder", idx))))
        conn.execute("DELETE FROM media_refs WHERE room_key=?", (room_key,))
        seen: set[str] = set()
        idx = 0
        for m, sort_order in normalized:
            object_key = str(m.get("objectKey") or "")
            if not object_key or object_key in seen:
                continue  # 防御性去重，避免同实体重复引用撞唯一约束
            seen.add(object_key)
            conn.execute(
                "INSERT INTO media_refs (room_key,object_key,file_name,kind,sort_order) "
                "VALUES (?,?,?,?,?)",
                (room_key, object_key, str(m.get("fileName") or ""),
                 str(m.get("kind") or "image"), int(sort_order)))
            idx += 1

    def _media_changed(self, conn, room_key: str, media: list[dict[str, Any]]) -> dict | None:
        cur = self._media(conn, room_key)
        cur_keys = [(m["objectKey"], m["kind"]) for m in cur]
        new_keys = [(str(m.get("objectKey") or ""), str(m.get("kind") or "image"))
                    for m in media]
        if cur_keys == new_keys:
            return None
        added = [k for k in new_keys if k not in cur_keys]
        removed = [k for k in cur_keys if k not in new_keys]

        def counts(items):
            images = sum(1 for _, kind in items if str(kind) != "video")
            videos = sum(1 for _, kind in items if str(kind) == "video")
            return images, videos

        added_images, added_videos = counts(added)
        removed_images, removed_videos = counts(removed)
        return {
            "added": len(added), "removed": len(removed),
            "addedImages": added_images, "addedVideos": added_videos,
            "removedImages": removed_images, "removedVideos": removed_videos,
        }

    # ------------------------------------------------------------------
    # 孤儿媒体扫描 / 清理（设置页「清理服务器孤儿媒体」）
    # ------------------------------------------------------------------
    def list_orphan_media(self, min_age_seconds: int = 3600) -> dict[str, Any]:
        """列出 media_refs 未引用的 houses/ 文件。

        - 只扫 houses/，不碰 profile/ share/ releases；
        - 默认跳过 1 小时内新文件，避免刚上传、事务还没提交的媒体被误删；
        - `.part` 临时文件不计入（上传中断残留由后续上传覆盖或单独清理）。
        """
        min_age = max(0, int(min_age_seconds))
        with self._lock:
            refs = {r["object_key"] for r in self._conn.execute(
                "SELECT object_key FROM media_refs").fetchall()}
            now = time.time()
            files = []
            total = 0
            for rel, size, mtime in self.media.iter_house_files():
                if rel in refs:
                    continue
                if min_age and (now - mtime) < min_age:
                    continue
                files.append({"objectKey": rel, "size": int(size),
                              "modifiedAt": datetime.fromtimestamp(
                                  mtime, timezone(timedelta(hours=8))
                              ).strftime("%Y-%m-%dT%H:%M:%S+08:00")})
                total += int(size)
            files.sort(key=lambda x: x["modifiedAt"])
        return {"files": files, "count": len(files), "totalBytes": total,
                "minAgeSeconds": min_age}

    def delete_orphan_media(self, object_keys: list[str],
                            min_age_seconds: int = 3600) -> dict[str, Any]:
        """删除指定孤儿文件；删除前二次核对 media_refs，已引用的文件一律跳过。"""
        min_age = max(0, int(min_age_seconds))
        keys = [str(k).strip() for k in (object_keys or []) if str(k).strip()]
        deleted, skipped = [], []
        with self._lock:
            refs = {r["object_key"] for r in self._conn.execute(
                "SELECT object_key FROM media_refs").fetchall()}
            now = time.time()
            for key in keys:
                if key in refs or not key.startswith("houses/"):
                    skipped.append({"objectKey": key, "reason": "referenced_or_invalid"})
                    continue
                path = self.media._resolve(key)
                if path is None or not path.is_file():
                    skipped.append({"objectKey": key, "reason": "not_found"})
                    continue
                if min_age and (now - path.stat().st_mtime) < min_age:
                    skipped.append({"objectKey": key, "reason": "too_new"})
                    continue
                if self.media.delete_rel(key):
                    deleted.append(key)
                else:
                    skipped.append({"objectKey": key, "reason": "delete_failed"})
        return {"ok": True, "deleted": deleted, "skipped": skipped}

    # ------------------------------------------------------------------
    # 文案组装
    # ------------------------------------------------------------------
    def _compose_new(self, room_key, fields, operator, now) -> tuple[str, str]:
        title = f"房源新增 · {room_key}"
        bits = [f"租金 {fields['price']}", f"房东 {fields['landlord'] or '—'}",
                f"状态 {STATUS_LABELS.get(fields['status'], fields['status'])}"]
        body = f"{operator} 新增房源（{human_time(now)}）：" + "，".join(bits)
        return title, body

    @staticmethod
    def _media_phrase(verb: str, images: int, videos: int, total: int) -> str:
        parts = []
        if images > 0:
            parts.append(f"{verb}图片 {images} 个")
        if videos > 0:
            parts.append(f"{'' if images > 0 else verb}视频 {videos} 个")
        if not parts and total > 0:
            parts.append(f"{verb}媒体 {total} 项")
        return "、".join(parts)

    @classmethod
    def _change_summary(cls, changes, media_changed) -> str:
        parts = []
        for key, old_val, new_val in changes:
            label = FIELD_LABELS.get(key, key)
            parts.append(f"{label} {_display(key, old_val)}→{_display(key, new_val)}")
        if media_changed:
            added = int(media_changed.get("added") or 0)
            removed = int(media_changed.get("removed") or 0)
            if added:
                parts.append(cls._media_phrase(
                    "新增", int(media_changed.get("addedImages") or 0),
                    int(media_changed.get("addedVideos") or 0), added))
            if removed:
                parts.append(cls._media_phrase(
                    "删除", int(media_changed.get("removedImages") or 0),
                    int(media_changed.get("removedVideos") or 0), removed))
        return "，".join(parts)

    def _compose_update(self, room_key, changes, media_changed, operator, now
                        ) -> tuple[str, str]:
        title = f"房源变更 · {room_key}"
        body = f"{operator} {self._change_summary(changes, media_changed) or '更新了房源'}（{human_time(now)}）"
        return title, body

    def _write_outbox(self, conn, event_id, room_key, action, operator, title, body,
                      data, origin_device_id, now, fields=None) -> None:
        """写待投递事件；统一补齐房源字段/操作人/操作时间，供后台逐字段占位符使用。"""
        payload = dict(data) if isinstance(data, dict) else {}
        # b82：scope=none 表示“只同步、不推送”，连 outbox 行都不要写。
        # 账本/字段审计/revision 仍照常推进，审计不静默。
        if str(payload.get("notifyScope") or "all").lower() == "none":
            return
        snapshot = fields if isinstance(fields, dict) else None
        if snapshot is None:
            row = conn.execute(
                "SELECT room_no,tower,landlord,layout,price,password,remark,status "
                "FROM houses WHERE room_key=?", (room_key,)).fetchone()
            if row is not None:
                snapshot = {
                    "roomNo": row["room_no"], "tower": row["tower"],
                    "landlord": row["landlord"], "layout": row["layout"],
                    "price": row["price"], "password": row["password"],
                    "remark": row["remark"], "status": row["status"],
                }
        if snapshot is not None:
            payload.setdefault("fields", snapshot)
        payload.setdefault("roomKey", room_key)
        payload.setdefault("operator", operator)
        payload.setdefault("eventTime", human_time(now))
        payload.setdefault("action", action)
        conn.execute(
            "INSERT INTO outbox (event_id,room_key,action,operator,title,body,data,"
            "origin_device_id,status,created_at) VALUES (?,?,?,?,?,?,?,?, 'pending',?)",
            (event_id, room_key, action, operator, title, body,
             json.dumps(payload, ensure_ascii=False), origin_device_id, iso(now)))

    # ------------------------------------------------------------------
    # outbox 投递对接
    # ------------------------------------------------------------------
    def pending_outbox(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM outbox WHERE status='pending' ORDER BY id LIMIT ?",
                (limit,)).fetchall()
            return [{"id": r["id"], "eventId": r["event_id"], "roomKey": r["room_key"],
                     "action": r["action"], "operator": r["operator"],
                     "title": r["title"], "body": r["body"],
                     "data": json.loads(r["data"] or "{}"),
                     "originDeviceId": r["origin_device_id"] or ""} for r in rows]

    def mark_outbox(self, outbox_id: int, status: str = "sent") -> None:
        with self._lock:
            self._conn.execute("UPDATE outbox SET status=? WHERE id=?",
                               (status, outbox_id))
            self._conn.commit()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total = self._conn.execute(
                "SELECT COUNT(*) c FROM houses WHERE is_deleted=0").fetchone()["c"]
            t1 = self._conn.execute(
                "SELECT COUNT(*) c FROM houses WHERE is_deleted=0 AND tower=1"
            ).fetchone()["c"]
            t2 = self._conn.execute(
                "SELECT COUNT(*) c FROM houses WHERE is_deleted=0 AND tower=2"
            ).fetchone()["c"]
            pending = self._conn.execute(
                "SELECT COUNT(*) c FROM outbox WHERE status='pending'").fetchone()["c"]
            available = self._conn.execute(
                "SELECT COUNT(*) c FROM houses WHERE is_deleted=0 AND status='available'"
            ).fetchone()["c"]
            rented = self._conn.execute(
                "SELECT COUNT(*) c FROM houses WHERE is_deleted=0 AND status='rented'"
            ).fetchone()["c"]
            metrics_row = self._conn.execute(
                "SELECT value FROM app_config WHERE key='notify_metrics'").fetchone()
            try:
                metrics = json.loads(metrics_row["value"] or "{}") if metrics_row else {}
            except json.JSONDecodeError:
                metrics = {}
            return {"total": total, "tower1": t1, "tower2": t2,
                    "pendingOutbox": pending, "available": available, "rented": rented,
                    "notifyNoDevice": int(metrics.get("noDevice") or 0),
                    "notifyNoDeviceAt": str(metrics.get("lastNoDeviceAt") or "")}

    def note_notify_no_device(self, event_key: str) -> None:
        """b82：广播没有接收设备时仍标 sent，但要留下次数和最后事件，便于后台排查。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM app_config WHERE key='notify_metrics'").fetchone()
            try:
                metrics = json.loads(row["value"] or "{}") if row else {}
            except json.JSONDecodeError:
                metrics = {}
            metrics["noDevice"] = int(metrics.get("noDevice") or 0) + 1
            metrics["lastNoDeviceEvent"] = str(event_key or "")[:120]
            metrics["lastNoDeviceAt"] = iso(now_local())
            self._conn.execute(
                "INSERT INTO app_config (key,value,updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                ("notify_metrics", json.dumps(metrics, ensure_ascii=False),
                 iso(now_local())))
            self._conn.commit()

    # ------------------------------------------------------------------
    # 远程配置（app_config：可变配置 / 在线更新块，服务器为权威）
    # ------------------------------------------------------------------
    def storage_stats(self) -> dict[str, Any]:
        """磁盘与房源媒体占用；设置页直接读这个口径。
        磁盘总量取根分区，媒体体积只统计 media/houses（不含备份/二维码）。
        """
        try:
            usage = shutil.disk_usage("/")
            total, used, free = usage.total, usage.used, usage.free
            percent = round(used / total * 100, 1) if total else 0.0
        except OSError:
            total = used = free = 0
            percent = 0.0
        media_bytes = 0
        media_files = 0
        houses_root = self.media.root / "houses"
        try:
            for item in houses_root.rglob("*"):
                if item.is_file():
                    media_files += 1
                    try:
                        media_bytes += item.stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass
        with self._lock:
            house_count = self._conn.execute(
                "SELECT COUNT(*) c FROM houses WHERE is_deleted=0").fetchone()["c"]
        return {
            "diskTotal": total,
            "diskUsed": used,
            "diskFree": free,
            "diskPercent": percent,
            "mediaBytes": media_bytes,
            "mediaFiles": media_files,
            "mediaRoot": str(self.media.root),
            "houseCount": house_count,
        }

    def config_get(self, key: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM app_config WHERE key=?", (key,)).fetchone()
        if row is None:
            return {}
        try:
            return json.loads(row["value"] or "{}")
        except json.JSONDecodeError:
            return {}

    def config_set(self, key: str, value: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO app_config (key,value,updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False), iso(now_local())))
            self._conn.commit()

    # ------------------------------------------------------------------
    # 名片（姓名 / 电话 / 二维码引用；二维码图片实体在 media.profile）
    # ------------------------------------------------------------------
    def _claim_legacy_profile(self, owner: str) -> None:
        """老库迁移：把唯一一条 owner='' 的名片认领给首个登录账号。调用方持锁。"""
        if not owner:
            return
        if self._conn.execute("SELECT 1 FROM profiles WHERE owner=?", (owner,)).fetchone():
            return
        old = self._conn.execute(
            "SELECT 1 FROM profiles WHERE owner=''").fetchone()
        if old:
            self._conn.execute(
                "UPDATE profiles SET owner=? WHERE owner=''", (owner,))
            self._conn.commit()

    def profile_get(self, owner: str = "") -> dict[str, Any]:
        owner = str(owner or "").strip()
        with self._lock:
            if owner:
                self._claim_legacy_profile(owner)
            row = self._conn.execute(
                "SELECT name,phone,qr_path,updated_at FROM profiles WHERE owner=?",
                (owner,)).fetchone()
        if row is None:
            return {"name": "", "phone": "", "qrPath": "", "updatedAt": ""}
        return {"name": row["name"], "phone": row["phone"],
                "qrPath": row["qr_path"], "updatedAt": row["updated_at"]}

    def profile_set(self, name: str, phone: str, qr_path: str = "",
                    owner: str = "") -> dict[str, Any]:
        owner = str(owner or "").strip()
        with self._lock:
            self._conn.execute(
                "INSERT INTO profiles (owner,name,phone,qr_path,updated_at) "
                "VALUES (?,?,?,?,?) ON CONFLICT(owner) DO UPDATE SET "
                "name=excluded.name, phone=excluded.phone, qr_path=excluded.qr_path, "
                "updated_at=excluded.updated_at",
                (owner, name, phone, qr_path, iso(now_local())))
            self._conn.commit()
        return self.profile_get(owner)

    # ------------------------------------------------------------------
    # 分享记录（取代旧桶 users/<u>/share_records.json）
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # 操作日志（云端日志区；服务器权威记录，App/后台共用）
    # ------------------------------------------------------------------
    def append_op(self, category: str, action: str, result: str,
                  detail: str = "", room: str = "", operator: str = "",
                  event_id: str = "") -> dict[str, Any]:
        """写一条操作日志；只追加，不进入房源账本/outbox。

        带 event_id 且已存在同一动作的日志行时改为更新该行（明细以最新汇总为准），
        用于旧客户端把一次删除拆成多次请求后只留一条操作日志。
        """
        now = now_local()
        with self._lock:
            if event_id:
                existing = self._conn.execute(
                    "SELECT id FROM ops WHERE event_id=? AND room=? "
                    "ORDER BY id DESC LIMIT 1", (str(event_id), str(room)[:120])).fetchone()
                if existing is not None:
                    self._conn.execute(
                        "UPDATE ops SET action=?,result=?,detail=?,operator=? WHERE id=?",
                        (str(action)[:120], str(result)[:40], str(detail)[:2000],
                         str(operator)[:80], int(existing["id"])))
                    self._conn.commit()
                    return {"ok": True, "id": existing["id"], "merged": True}
            cur = self._conn.execute(
                "INSERT INTO ops (ts,category,action,result,detail,room,operator,event_id) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (human_time(now), str(category)[:80], str(action)[:120],
                 str(result)[:40], str(detail)[:2000], str(room)[:120],
                 str(operator)[:80], str(event_id or "")[:80]))
            self._conn.commit()
            return {"ok": True, "id": cur.lastrowid}

    def list_ops(self, limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 200), 500))
        with self._lock:
            rows = self._conn.execute(
                "SELECT id,ts,category,action,result,detail,room,operator "
                "FROM ops ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{
            "id": str(r["id"]),
            "t": r["ts"],
            "op": f"{r['category']}·{r['action']}·{r['result']}",
            "room": r["room"],
            "user": r["operator"],
            "detail": r["detail"],
        } for r in rows]

    def delete_op(self, op_id: str = "", t: str = "", op: str = "",
                  room: str = "", user: str = "", detail: str = "") -> bool:
        with self._lock:
            conn = self._conn
            if str(op_id or "").strip().isdigit():
                conn.execute("DELETE FROM ops WHERE id=?", (int(op_id),))
            else:
                # 兼容旧云端复合键删除：字段全等才删，避免误删同分钟其他记录
                conn.execute(
                    "DELETE FROM ops WHERE ts=? AND (?='' OR category||'·'||action||'·'||result=?) "
                    "AND room=? AND operator=? AND detail=?",
                    (t, op, op, room, user, detail))
            conn.commit()
            return True

    def share_records_add(self, room_key: str, channel: str, summary: str,
                          operator: str, *, kind: str = "single",
                          mode: str = "masked", room_keys: list[str] | None = None,
                          token: str = "", url: str = "", name: str = "",
                          phone: str = "", expires_at: int = 0,
                          revoke_list: bool = False, owner: str = "") -> dict[str, Any]:
        owner = str(owner or "").strip()
        if revoke_list and kind == "list":
            with self._lock:
                if owner:
                    self._claim_legacy_shares(owner)
                self._conn.execute(
                    "UPDATE share_records SET revoked=1 WHERE kind='list' AND revoked=0"
                    + (" AND owner=?" if owner else ""),
                    ((owner,) if owner else ()))
                self._conn.commit()
        rk_json = json.dumps(room_keys or [], ensure_ascii=False)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO share_records "
                "(room_key,ts,channel,summary,operator,kind,mode,owner,room_keys,token,url,name,phone,expires_at,revoked) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
                (room_key, iso(now_local()), channel, summary, operator,
                 kind, mode, owner, rk_json, token, url, name, phone, int(expires_at)))
            self._conn.commit()
            rec = {"id": cur.lastrowid, "roomKey": room_key,
                   "ts": iso(now_local()), "channel": channel,
                   "summary": summary, "operator": operator, "owner": owner,
                   "kind": kind, "mode": mode, "roomKeys": room_keys or [],
                   "token": token, "url": url, "name": name, "phone": phone,
                   "expiresAt": int(expires_at), "revoked": False}
        return rec

    def share_record_finalize(self, share_id: int, token: str, url: str,
                              expires_at: int) -> dict[str, Any] | None:
        with self._lock:
            self._conn.execute(
                "UPDATE share_records SET token=?,url=?,expires_at=? WHERE id=?",
                (token, url, int(expires_at), int(share_id)))
            self._conn.commit()
        return self.share_record_get(share_id)

    def share_record_get(self, share_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM share_records WHERE id=?", (int(share_id),)).fetchone()
        return self._share_row(row) if row else None

    def _claim_legacy_shares(self, owner: str) -> None:
        """老库迁移：把没有归属的旧分享记录认领给首个登录账号。调用方持锁。"""
        if owner:
            self._conn.execute(
                "UPDATE share_records SET owner=? WHERE owner=''", (owner,))
            self._conn.commit()

    def share_record_latest_by_room(self, room_key: str) -> dict[str, Any] | None:
        """取该房号最近一条单房分享记录（含已撤销/已过期）。

        用于旧的 ?roomKey=&n=&p= 名片式分享地址：链接本身不带 token，服务端按房号
        回查最近一条记录来统计访问、沿用分享设置，并据此判断是否已被撤销。
        调用方负责判断 revoked / expiresAt。
        """
        room_key = str(room_key or "").strip()
        if not room_key:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM share_records WHERE room_key=? AND kind='single' "
                "ORDER BY id DESC LIMIT 1", (room_key,)).fetchone()
        return self._share_row(row) if row else None

    def share_record_by_token(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM share_records WHERE token=?", (token,)).fetchone()
        return self._share_row(row) if row else None

    def share_records_list(self, limit: int = 200, owner: str = "") -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 200), 500))
        owner = str(owner or "").strip()
        with self._lock:
            if owner:
                self._claim_legacy_shares(owner)
                rows = self._conn.execute(
                    "SELECT * FROM share_records WHERE owner=? ORDER BY id DESC LIMIT ?",
                    (owner, limit)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM share_records WHERE owner='' ORDER BY id DESC LIMIT ?",
                    (limit,)).fetchall()
        return [self._share_row(r) for r in rows]

    def share_records_revoke_all(self, kind: str = "list", owner: str = "") -> int:
        owner = str(owner or "").strip()
        with self._lock:
            if owner:
                self._claim_legacy_shares(owner)
            cur = self._conn.execute(
                "UPDATE share_records SET revoked=1 WHERE kind=? AND revoked=0"
                + (" AND owner=?" if owner else " AND owner=''"),
                ((kind, owner) if owner else (kind,)))
            self._conn.commit()
            return int(cur.rowcount or 0)

    def register_share_asset(self, share_id: int, rel: str) -> str:
        """给脱敏页的媒体文件分配不透明资产别名，URL 不出现房号/文件名。"""
        sid, rel = int(share_id or 0), str(rel or "")
        if not sid or not rel:
            return ""
        with self._lock:
            row = self._conn.execute(
                "SELECT asset FROM share_assets WHERE share_id=? AND rel=?",
                (sid, rel)).fetchone()
            if row:
                return str(row["asset"])
            asset = secrets.token_urlsafe(16)
            self._conn.execute(
                "INSERT INTO share_assets (asset,share_id,rel,ts) VALUES (?,?,?,?)",
                (asset, sid, rel, iso(now_local())))
            self._conn.commit()
            return asset

    def resolve_share_asset(self, share_id: int, asset: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT rel FROM share_assets WHERE share_id=? AND asset=?",
                (int(share_id or 0), str(asset or ""))).fetchone()
            return str(row["rel"]) if row else ""

    def share_visit_add(self, share_id: int, room_key: str, mode: str,
                        ref: str, visitor: str, ip_hash: str, ua: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO share_visits (ts,share_id,room_key,mode,ref,visitor,ip_hash,ua) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (iso(now_local()), int(share_id or 0), room_key[:120], mode[:20],
                 ref[:160], visitor[:60], ip_hash[:64], ua[:160]))
            self._conn.commit()

    def share_stats(self, days: int = 30, owner: str = "") -> dict[str, Any]:
        """获客分析：按天、分享方式、来源、房源汇总；不含原始 IP。b44 按 owner 隔离。"""
        days = max(1, min(int(days or 30), 365))
        owner = str(owner or "").strip()
        since = (now_local() - timedelta(days=days)).strftime("%Y-%m-%dT00:00:00+08:00")
        with self._lock:
            if owner:
                self._claim_legacy_shares(owner)
                rows = self._conn.execute(
                    "SELECT v.ts,v.share_id,v.room_key,v.mode,v.ref,v.visitor "
                    "FROM share_visits v JOIN share_records s ON s.id=v.share_id "
                    "WHERE v.ts>=? AND s.owner=? ORDER BY v.id DESC",
                    (since, owner)).fetchall()
                share_count = self._conn.execute(
                    "SELECT COUNT(*) c FROM share_records WHERE ts>=? AND owner=?",
                    (since, owner)).fetchone()["c"]
            else:
                rows = self._conn.execute(
                    "SELECT ts,share_id,room_key,mode,ref,visitor FROM share_visits "
                    "WHERE ts>=? AND share_id IN "
                    "(SELECT id FROM share_records WHERE owner='') ORDER BY id DESC",
                    (since,)).fetchall()
                share_count = self._conn.execute(
                    "SELECT COUNT(*) c FROM share_records WHERE ts>=? AND owner=''",
                    (since,)).fetchone()["c"]
        daily: dict[str, int] = {}
        modes: dict[str, int] = {}
        rooms: dict[str, int] = {}
        refs: dict[str, int] = {}
        visitors: set[str] = set()
        for r in rows:
            day = str(r["ts"])[:10]
            daily[day] = daily.get(day, 0) + 1
            modes[r["mode"] or "unknown"] = modes.get(r["mode"] or "unknown", 0) + 1
            if r["room_key"]:
                rooms[r["room_key"]] = rooms.get(r["room_key"], 0) + 1
            ref = (r["ref"] or "").split("?")[0][:80] or "直接打开/无来源"
            refs[ref] = refs.get(ref, 0) + 1
            if r["visitor"]:
                visitors.add(str(r["visitor"]))
        return {
            "days": days,
            "visits": len(rows),
            "visitors": len(visitors),
            "shares": int(share_count),
            "daily": [{"date": k, "visits": v} for k, v in sorted(daily.items())],
            "modes": [{"mode": k, "visits": v} for k, v in sorted(modes.items(), key=lambda x: -x[1])],
            "rooms": [{"roomKey": k, "visits": v} for k, v in sorted(rooms.items(), key=lambda x: -x[1])][:30],
            "refs": [{"ref": k, "visits": v} for k, v in sorted(refs.items(), key=lambda x: -x[1])][:30],
        }

    def _share_row(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            room_keys = json.loads(row["room_keys"] or "[]")
        except Exception:
            room_keys = []
        return {
            "id": row["id"], "roomKey": row["room_key"], "ts": row["ts"],
            "channel": row["channel"], "summary": row["summary"],
            "operator": row["operator"], "kind": row["kind"],
            "mode": row["mode"], "owner": row["owner"] if "owner" in row.keys() else "",
            "roomKeys": room_keys,
            "token": row["token"], "url": row["url"],
            "name": row["name"], "phone": row["phone"],
            "expiresAt": row["expires_at"], "revoked": bool(row["revoked"]),
        }

    # ------------------------------------------------------------------
    # 公开选房（脱敏，免鉴权；H5 / 公开链接用）
    # ------------------------------------------------------------------
    def public_rooms(self, mode: str = "masked") -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT room_key,room_no,tower,layout,price,status FROM houses "
                "WHERE is_deleted=0 AND status='available' "
                "ORDER BY tower, room_no").fetchall()
            media_map = self._media_map(self._conn, [r["room_key"] for r in rows])
            out = []
            for r in rows:
                media = media_map.get(r["room_key"], [])
                item = {
                    "roomKey": r["room_key"], "layout": r["layout"],
                    "status": r["status"],
                    "media": [{"objectKey": m["objectKey"], "fileName": m["fileName"],
                               "kind": m["kind"], "sortOrder": m["sortOrder"]}
                              for m in media],
                }
                if mode == "full":
                    item.update({"roomNo": r["room_no"], "tower": r["tower"],
                                 "price": r["price"]})
                out.append(item)
        return out

    def public_single(self, room_key: str, mode: str = "masked") -> dict[str, Any] | None:
        """公开只读单房；masked 不含房号/租金/房东/密码/备注，full 全量。仅待租、未删。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT room_key,room_no,tower,layout,price,password,remark,landlord,status FROM houses "
                "WHERE room_key=? AND is_deleted=0 AND status='available'",
                (room_key,)).fetchone()
            if row is None:
                return None
            media = self._media(self._conn, row["room_key"])
            item = {
                "roomKey": row["room_key"], "layout": row["layout"],
                "status": row["status"],
                "media": [{"objectKey": m["objectKey"], "fileName": m["fileName"],
                           "kind": m["kind"], "sortOrder": m["sortOrder"]}
                          for m in media],
            }
            if mode == "full":
                item.update({
                    "roomNo": row["room_no"], "tower": row["tower"],
                    "price": row["price"], "password": row["password"],
                    "remark": row["remark"], "landlord": row["landlord"],
                })
            return item
