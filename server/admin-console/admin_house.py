#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公寓管家 · 管理后台 —— 房源数据 / 媒体 / 账本 / 导出（admin_house）
==================================================================
复用 house-keeper HouseStore（SQLite 权威库），不另建表：
- 房源列表（检索/座别/状态过滤，含回收站）、详情、字段修改、删除/恢复。
- 媒体清单与调阅候选链接；账本事件查看（追加式审计流，历史事件不改写）。
- 全量导出 JSON / CSV。

口径说明：
- 字段修改走 upsert_house，自动写账本事件与 outbox；后台 operator 固定 "admin"。
- 历史账本事件为审计记录，不提供改写；如需追加管理员备注，后续在存储层补 append_ledger。
- 媒体对象存服务器本地磁盘（media_v2）；后台返回媒体清单与 objectKey，调阅走公开媒体接口。
"""

from __future__ import annotations

import csv
import io
import json
import time
from typing import Any


def _matches(house: dict[str, Any], q: str, tower: str, status: str) -> bool:
    if q:
        ql = q.lower()
        hay = " ".join(str(house.get(k, "")) for k in
                       ("roomNo", "landlord", "layout", "remark", "roomKey")).lower()
        if ql not in hay:
            return False
    if tower:
        if str(house.get("tower")) != str(tower):
            return False
    if status:
        if str(house.get("status")) != str(status):
            return False
    return True


class HouseConsole:
    def __init__(self, store: Any, hub: Any = None) -> None:
        self.store = store
        self.hub = hub

    def deliver_pending(self) -> None:
        """后台写完房源后立即尝试投递 outbox；真正的发送只走 house_api 一条路。"""
        if self.hub is None:
            return
        try:
            import house_api as ha
        except ImportError:
            import sys
            from pathlib import Path as _P
            sys.path.insert(0, str(_P(__file__).resolve().parent.parent / "house-keeper"))
            import house_api as ha
        ha.deliver_pending(self.store, self.hub)

    def list(self, q: str = "", tower: str = "", status: str = "",
             include_deleted: bool = False, page: int = 1,
             page_size: int = 0) -> dict[str, Any]:
        doc = self.store.list_houses(include_deleted=include_deleted)
        houses = [h for h in doc.get("houses", []) if _matches(h, q, tower, status)]
        total = len(houses)
        # 管理后台列表默认全量（兼容旧调用）；传 page_size 时按页返回。
        # 页面分页由服务端切片，避免 241 套之后继续全量渲染拖慢浏览器。
        page = max(1, int(page or 1))
        page_size = max(0, int(page_size or 0))
        if page_size:
            start = (page - 1) * page_size
            page_houses = houses[start:start + page_size]
            total_pages = max(1, (total + page_size - 1) // page_size)
        else:
            page_houses = houses
            total_pages = 1
        stats = self.store.stats()
        return {
            "ok": True,
            "count": total,
            "total": total,
            "returned": len(page_houses),
            "page": page,
            "pageSize": page_size,
            "totalPages": total_pages,
            "stats": stats,
            "houses": page_houses,
        }

    def detail(self, room_key: str) -> dict[str, Any] | None:
        house = self.store.get_house(room_key)
        if house is None:
            return None
        house["ledger"] = self.store.ledger(room_key)
        return house

    def create(self, room_key: str, fields: dict[str, Any], notify_scope: str = "all",
               notify_user_token: str = "") -> dict[str, Any]:
        """后台新增房源：复用 upsert_house，写入账本与 outbox。"""
        existing = self.store.get_house(room_key)
        if existing is not None:
            return {"ok": False, "error": "exists", "detail": "该房号已存在，请直接编辑"}
        tower = int(fields.get("tower") or (2 if str(room_key).startswith("2-") else 1))
        payload = {
            "roomKey": room_key,
            "roomNo": str(fields.get("roomNo") or str(room_key).replace("1-", "", 1).replace("2-", "", 1)),
            "tower": tower,
            "landlord": str(fields.get("landlord") or ""),
            "layout": str(fields.get("layout") or ""),
            "price": fields.get("price", 0),
            "password": str(fields.get("password") or ""),
            "remark": str(fields.get("remark") or ""),
            "status": str(fields.get("status") or "available"),
            "media": [],
        }
        try:
            doc = self.store.upsert_house(
                payload, operator="admin", origin_device_id="admin-web",
                notify_scope=notify_scope, notify_user_token=notify_user_token)
            self.store.append_op(
                "房源", "后台新增房源", "成功",
                "新增房号：" + room_key, room_key, "admin")
            return {"ok": True, "house": doc}
        except Exception as e:
            return {"ok": False, "error": type(e).__name__, "detail": str(e)[:200]}

    def update(self, room_key: str, fields: dict[str, Any], notify_scope: str = "all",
               notify_user_token: str = "") -> dict[str, Any]:
        existing = self.store.get_house(room_key, with_media=False)
        if existing is None:
            return {"ok": False, "error": "not_found"}
        payload = {
            "roomKey": room_key,
            "roomNo": fields.get("roomNo", existing.get("roomNo")),
            "tower": fields.get("tower", existing.get("tower")),
            "landlord": fields.get("landlord", existing.get("landlord")),
            "layout": fields.get("layout", existing.get("layout")),
            "price": fields.get("price", existing.get("price")),
            "password": fields.get("password", existing.get("password")),
            "remark": fields.get("remark", existing.get("remark")),
            "status": fields.get("status", existing.get("status")),
            "media": existing.get("media", []),
        }
        try:
            doc = self.store.upsert_house(
                payload, operator="admin", origin_device_id="admin-web",
                notify_scope=notify_scope, notify_user_token=notify_user_token)
            changed = [k for k in ("roomNo", "tower", "landlord", "layout",
                                  "price", "password", "remark", "status")
                       if str(fields.get(k, existing.get(k))) != str(existing.get(k))]
            self.store.append_op(
                "房源", "后台修改房源", "成功",
                "修改字段：" + ("、".join(changed) if changed else "无字段变化"),
                room_key, "admin")
            return {"ok": True, "house": doc}
        except Exception as e:
            return {"ok": False, "error": type(e).__name__, "detail": str(e)[:200]}

    def delete(self, room_key: str, notify_scope: str = "all",
               notify_user_token: str = "") -> dict[str, Any]:
        """后台删除 = 永久删除：房源/账本/媒体引用一起清掉，不进回收站。"""
        try:
            doc = self.store.hard_delete(
                room_key, "admin", "admin-web",
                notify_scope=notify_scope, notify_user_token=notify_user_token)
            self.store.append_op(
                "房源", "后台彻底删除房源", "成功",
                "后台永久删除房源、账本与媒体", room_key, "admin")
            return {"ok": True, **doc}
        except Exception as e:
            return {"ok": False, "error": type(e).__name__, "detail": str(e)[:200]}

    def set_deleted(self, room_key: str, deleted: bool, notify_scope: str = "all",
                    notify_user_token: str = "") -> dict[str, Any]:
        try:
            doc = self.store.set_deleted(
                room_key, deleted, "admin", "admin-web",
                notify_scope=notify_scope, notify_user_token=notify_user_token)
            self.store.append_op(
                "房源", "后台恢复房源" if not deleted else "后台删除房源", "成功",
                "后台" + ("恢复" if not deleted else "移入回收站"),
                room_key, "admin")
            return {"ok": True, **doc}
        except Exception as e:
            return {"ok": False, "error": type(e).__name__, "detail": str(e)[:200]}

    def ledger(self, room_key: str) -> list[dict[str, Any]]:
        return self.store.ledger(room_key)

    def media_bytes(self, room_key: str, file_name: str):
        """后台详情/编辑弹窗读真实媒体二进制（Cookie 会话鉴权，不暴露公开目录）。"""
        rel = self.store.media.rel_house(room_key, file_name)
        data = self.store.media.read_house_media(room_key, file_name)
        if data is None:
            return None, None
        return data, self.store.media.guess_content_type(rel_path=rel)

    def config_get(self) -> dict[str, Any]:
        return {"ok": True, "config": self.store.config_get("app")}

    def config_set(self, value: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value, dict):
            return {"ok": False, "error": "bad_json"}
        self.store.config_set("app", value)
        return {"ok": True, "config": self.store.config_get("app")}

    def share_stats(self, days: int = 30) -> dict[str, Any]:
        return {"ok": True, **self.store.share_stats(days)}

    def share_records(self, limit: int = 200) -> dict[str, Any]:
        return {"ok": True, "records": self.store.share_records_list(limit)}


    def export_json(self) -> tuple[bytes, str]:
        doc = self.store.list_houses(include_deleted=False)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        return (json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8"),
                f"houses-{stamp}.json")

    def export_csv(self) -> tuple[bytes, str]:
        doc = self.store.list_houses(include_deleted=False)
        cols = ["roomKey", "roomNo", "tower", "landlord", "layout", "price",
                "status", "remark", "password", "revision", "isDeleted",
                "createdAt", "updatedAt", "updatedBy", "mediaCount"]
        buf = io.StringIO()
        buf.write("\ufeff")  # BOM，Excel 打开中文不乱码
        writer = csv.writer(buf)
        writer.writerow(cols)
        for h in doc.get("houses", []):
            writer.writerow([
                h.get("roomKey", ""), h.get("roomNo", ""), h.get("tower", ""),
                h.get("landlord", ""), h.get("layout", ""), h.get("price", ""),
                h.get("status", ""), h.get("remark", ""), h.get("password", ""),
                h.get("revision", ""), h.get("isDeleted", False),
                h.get("createdAt", ""), h.get("updatedAt", ""), h.get("updatedBy", ""),
                len(h.get("media", [])),
            ])
        stamp = time.strftime("%Y%m%d-%H%M%S")
        return buf.getvalue().encode("utf-8-sig"), f"houses-{stamp}.csv"
