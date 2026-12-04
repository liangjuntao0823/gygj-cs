#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""房源板块服务端单测：HouseStore(SQLite) + notify_hub.broadcast + house_api 路由。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "notify-hub"))
sys.path.insert(0, str(HERE.parent / "meter-watch"))

import house_store as hs_mod  # noqa: E402
import notify_hub as nh  # noqa: E402


def make_house(room_key="1-2059", price=1100, landlord="康", status="available",
               media=None, tower=1):
    return {
        "roomKey": room_key, "roomNo": room_key, "tower": tower, "landlord": landlord,
        "layout": "单间", "price": price, "password": "", "remark": "",
        "status": status, "media": media or [],
    }


class FakeSender:
    def __init__(self):
        self.calls = []

    def __call__(self, base, key, payload, timeout=8):
        self.calls.append((key, payload))
        return True, 200, {"code": 200}


class HouseStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "house.db"
        self.store = hs_mod.HouseStore(self.db)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_insert(self):
        doc = self.store.upsert_house(make_house(), operator="涛(iPhone)",
                                     origin_device_id="dev_origin")
        self.assertEqual(doc["revision"], 1)
        self.assertFalse(doc["isDeleted"])
        pending = self.store.pending_outbox()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["originDeviceId"], "dev_origin")

    def test_outbox_carries_house_fields_for_templates(self):
        """后台房源模板需要逐字段占位符，outbox 必须带完整字段快照。"""
        self.store.upsert_house(make_house(), operator="涛(iPhone)")
        item = self.store.pending_outbox()[-1]
        data = item["data"]
        self.assertEqual(data["roomKey"], "1-2059")
        self.assertEqual(data["operator"], "涛(iPhone)")
        self.assertEqual(data["action"], "新增房源")
        self.assertTrue(data["eventTime"])
        self.assertEqual(data["fields"]["landlord"], "康")
        self.assertEqual(data["fields"]["price"], 1100)
        self.assertEqual(data["fields"]["status"], "available")
        self.store.mark_outbox(item["id"], "sent")

        self.store.upsert_house(make_house(price=1200), operator="涛(iPhone)",
                                expected_revision=1)
        item = self.store.pending_outbox()[-1]
        data = item["data"]
        self.assertEqual(data["fields"]["price"], 1200)
        self.assertEqual(data["changeSummary"], "租金 1100→1200")
        self.store.mark_outbox(item["id"], "sent")

        self.store.hard_delete("1-2059", operator="涛(iPhone)", expected_revision=2)
        item = self.store.pending_outbox()[-1]
        data = item["data"]
        self.assertEqual(data["action"], "删除房源")
        self.assertEqual(data["fields"]["price"], 1200)
        self.assertEqual(data["fields"]["landlord"], "康")

    def test_prune_history_keeps_pending_and_removes_old_rows(self):
        """保留策略只清已发送 outbox 和旧日志，pending outbox 绝不能被清。"""
        self.store.upsert_house(make_house(), operator="涛(iPhone)")
        self.store._conn.execute(
            "UPDATE outbox SET status='sent', created_at='2020-01-01T00:00:00+08:00'")
        self.store._conn.execute(
            "INSERT INTO ops (ts,category,action,result,detail,room,operator)"
            " VALUES ('2020-01-01T00:00:00+08:00','测试','旧日志','成功','','','')")
        self.store._conn.execute(
            "INSERT INTO house_audit_log (event_id,room_key,field,old_value,new_value,operator,ts)"
            " VALUES ('ev_old','1-2059','price','1','2','涛','2020-01-01T00:00:00+08:00')")
        self.store._conn.execute(
            "INSERT INTO outbox (event_id,room_key,action,operator,title,body,data,status,created_at)"
            " VALUES ('ev_pending','1-2059','测试','涛','待发','','{}','pending','2020-01-01T00:00:00+08:00')")
        self.store._conn.commit()
        removed = self.store.prune_history(outbox_days=30, ops_days=180,
                                           audit_days=365, visit_days=365)
        self.assertEqual(removed["outbox"], 1)
        self.assertEqual(removed["ops"], 1)
        self.assertEqual(removed["house_audit_log"], 1)
        self.assertEqual(self.store._conn.execute(
            "SELECT COUNT(*) FROM outbox WHERE status='pending'").fetchone()[0], 1)

    def test_hard_delete_cascades_media_ledger_audit_share(self):
        """删一套房必须连媒体、账本/字段变更、审计、分享记录与访问一起清掉。"""
        media = [{"objectKey": "houses/1-2059/a.jpg", "kind": "image"}]
        self.store.media.save_house_media("1-2059", "a.jpg", b"abc")
        self.store.upsert_house(make_house(media=media), operator="涛(iPhone)")
        self.store.upsert_house(make_house(price=1200, media=media), operator="涛(iPhone)")
        rec = self.store.share_records_add("1-2059", "wechat", "分享", "涛(iPhone)")
        self.store._conn.execute(
            "INSERT INTO share_visits (ts,share_id,room_key,mode,ref,visitor,ip_hash,ua)"
            " VALUES ('2026-11-29T10:00:00','?','1-2059','masked','','','','')".replace("'?'", str(rec["id"])))
        self.store._conn.execute(
            "INSERT INTO house_audit_log (event_id,room_key,field,old_value,new_value,operator,ts)"
            " VALUES ('ev_test','1-2059','price','1100','1200','涛','2026-11-29T10:00:00')")
        self.store._conn.commit()
        self.store.hard_delete("1-2059", operator="涛(iPhone)")
        for table in ("houses", "ledger_events", "field_changes", "media_refs",
                      "media_hashes", "house_audit_log", "share_records", "share_visits"):
            col = "room_key" if table != "field_changes" else "event_id"
            if table == "field_changes":
                continue
            n = self.store._conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {col}='1-2059'").fetchone()[0]
            self.assertEqual(n, 0, table)
        self.assertIsNone(self.store.media.house_media_path("1-2059", "a.jpg"))

    def test_update_diff_and_revision(self):
        self.store.upsert_house(make_house(price=1100), operator="涛(iPhone)")
        doc = self.store.upsert_house(make_house(price=1200), operator="涛(iPhone)")
        self.assertEqual(doc["revision"], 2)
        led = self.store.ledger("1-2059")
        self.assertEqual(len(led), 2)
        changes = led[0]["fieldChanges"]
        self.assertTrue(any(c["field"] == "price" and c["newValue"] == "1200"
                            for c in changes))
        self.assertEqual(len(self.store.pending_outbox()), 2)

    def test_no_change_no_event(self):
        self.store.upsert_house(make_house(), operator="涛(iPhone)")
        before = len(self.store.pending_outbox())
        self.store.upsert_house(make_house(), operator="涛(iPhone)")
        self.assertEqual(len(self.store.pending_outbox()), before)

    def test_create_only_rejects_duplicate_room(self):
        """新增房源必须同座同房号唯一；服务器已有该房时不能被新设备覆盖。"""
        self.store.upsert_house(make_house("1-2334上"), operator="A(iPhone)")
        with self.assertRaises(hs_mod.DuplicateHouse) as ctx:
            self.store.upsert_house(make_house("1-2334上", price=999),
                                    operator="B(iPhone)", create_only=True)
        self.assertEqual(ctx.exception.room_key, "1-2334上")
        doc = self.store.get_house("1-2334上")
        self.assertEqual(doc["price"], 1100)

    def test_revision_conflict(self):
        self.store.upsert_house(make_house(), operator="涛(iPhone)")
        with self.assertRaises(hs_mod.RevisionConflict):
            self.store.upsert_house(make_house(price=999), operator="涛(iPhone)",
                                   expected_revision=99)

    def test_field_level_merge_non_overlap(self):
        """两边改不同字段：自动合并；只改一边的字段不被旧快照回滚。"""
        first = self.store.upsert_house(make_house(price=1100), operator="A(iPhone)")
        base = {"roomNo": first["roomNo"], "tower": first["tower"],
                "landlord": first["landlord"], "layout": first["layout"],
                "price": first["price"], "password": first["password"],
                "remark": first["remark"], "status": first["status"]}
        # 服务器另一台设备改了备注
        server = make_house(price=1100, landlord="康")
        server["remark"] = "服务器备注"
        self.store.upsert_house(server, operator="B(iPhone)",
                                expected_revision=first["revision"])
        # 本机基于旧快照改租金
        client = make_house(price=1250, landlord="康")
        client["base"] = base
        doc = self.store.upsert_house(client, operator="A(iPhone)")
        self.assertEqual(doc["price"], 1250)
        self.assertEqual(doc["remark"], "服务器备注")

    def test_field_level_changed_only_overwrites_named_fields(self):
        """b31：只提交 changed 中的字段；编辑备注不能把别人刚改的租金带回旧值。

        同字段两边都改时后写入者优先（不再抛 FieldConflict）。
        """
        first = self.store.upsert_house(make_house(price=900), operator="A(iPhone)")
        base = {k: first[k] for k in ("roomNo", "tower", "landlord", "layout",
                                      "price", "password", "remark", "status")}
        # B 设备把租金改成 1000
        self.store.upsert_house(make_house(price=1000), operator="B(iPhone)",
                                expected_revision=first["revision"])
        # A 设备只改备注：payload 仍带旧租金 900，但 changed 只有 remark
        client = make_house(price=900, landlord="康")
        client["remark"] = "备注2"
        client["base"] = base
        client["changed"] = ["remark"]
        doc = self.store.upsert_house(client, operator="A(iPhone)")
        self.assertEqual(doc["price"], 1000)
        self.assertEqual(doc["remark"], "备注2")

        # 两台同时改备注：后写入者覆盖
        client2 = make_house(price=1000, landlord="康")
        client2["remark"] = "后写的备注"
        client2["base"] = doc
        client2["changed"] = ["remark"]
        doc2 = self.store.upsert_house(client2, operator="C(iPhone)")
        self.assertEqual(doc2["remark"], "后写的备注")
        self.assertEqual(doc2["price"], 1000)

    def test_field_level_conflict_same_field(self):
        """同字段两边都改：拒绝覆盖并返回明细。"""
        first = self.store.upsert_house(make_house(price=1100), operator="A(iPhone)")
        base = {"roomNo": first["roomNo"], "tower": first["tower"],
                "landlord": first["landlord"], "layout": first["layout"],
                "price": first["price"], "password": first["password"],
                "remark": first["remark"], "status": first["status"]}
        self.store.upsert_house(make_house(price=1300), operator="B(iPhone)",
                                expected_revision=first["revision"])
        client = make_house(price=1200)
        client["base"] = base
        with self.assertRaises(hs_mod.FieldConflict) as ctx:
            self.store.upsert_house(client, operator="A(iPhone)")
        self.assertEqual(ctx.exception.conflicts[0]["field"], "price")
        self.assertEqual(self.store.get_house("1-2059")["price"], 1300)

    def test_media_union_keeps_server_media(self):
        """只带本次新媒体：服务器原有媒体不能被覆盖掉。"""
        a = {"objectKey": "houses/1-2059/a.jpg", "fileName": "a.jpg", "kind": "image"}
        b = {"objectKey": "houses/1-2059/b.jpg", "fileName": "b.jpg", "kind": "image"}
        self.store.media.house_path("1-2059", "a.jpg").parent.mkdir(parents=True, exist_ok=True)
        self.store.media.house_path("1-2059", "a.jpg").write_bytes(b"a")
        first = self.store.upsert_house(make_house(media=[a]), operator="A(iPhone)")
        # b 必须真实存在磁盘（houses/ 前缀会做存在性校验）
        self.store.media.house_path("1-2059", "b.jpg").parent.mkdir(parents=True, exist_ok=True)
        self.store.media.house_path("1-2059", "b.jpg").write_bytes(b"x")
        payload = make_house(media=[a, b])
        payload["baseMedia"] = [a["objectKey"]]
        doc = self.store.upsert_house(payload, operator="B(iPhone)",
                                      expected_revision=first["revision"])
        keys = [m["objectKey"] for m in doc["media"]]
        self.assertIn(a["objectKey"], keys)
        self.assertIn(b["objectKey"], keys)

    def test_rejects_legacy_h_media_ref(self):
        """旧 h/ 媒体键已经清理，新写入必须拒绝，不能静默保留。"""
        legacy = {"objectKey": "h/1-2059/a.jpg", "fileName": "a.jpg",
                  "kind": "image"}
        with self.assertRaises(ValueError):
            self.store.upsert_house(make_house(media=[legacy]), operator="A(iPhone)")
        self.assertIsNone(self.store.get_house("1-2059"))

    def test_update_rejects_legacy_h_media_ref(self):
        """编辑保存也不能把旧 h/ 引用重新写回服务器。"""
        first = self.store.upsert_house(make_house(), operator="A(iPhone)")
        legacy = {"objectKey": "h/1-2059/a.jpg", "fileName": "a.jpg",
                  "kind": "image"}
        with self.assertRaises(ValueError):
            self.store.upsert_house(make_house(price=1200, media=[legacy]),
                                    operator="A(iPhone)",
                                    expected_revision=first["revision"])
        self.assertEqual(self.store.get_house("1-2059")["price"], 1100)

    def test_rename_rejects_legacy_h_media_ref(self):
        """改房号也不能把旧 h/ 引用迁到新房号目录。"""
        self.store.media.save_house_media("1-2059", "a.jpg", b"a")
        first = self.store.upsert_house(
            make_house(media=[{"objectKey": "houses/1-2059/a.jpg",
                               "fileName": "a.jpg", "kind": "image"}]),
            operator="A(iPhone)")
        legacy = {"objectKey": "h/1-2059/a.jpg", "fileName": "a.jpg",
                  "kind": "image"}
        with self.assertRaises(ValueError):
            self.store.move_house(
                "1-2059", make_house("1-2060", media=[legacy]),
                operator="A(iPhone)", expected_revision=first["revision"])
        self.assertIsNotNone(self.store.get_house("1-2059"))
        self.assertIsNone(self.store.get_house("1-2060"))

    def test_validation_rejects_bad_values(self):
        for bad in (make_house(price=-100), make_house(status="whatever"),
                    make_house(tower=99)):
            with self.assertRaises(ValueError):
                self.store.upsert_house(bad, operator="A(iPhone)")

    def test_orphan_scan_and_delete_skips_referenced(self):
        a = {"objectKey": "houses/1-2059/a.jpg", "fileName": "a.jpg", "kind": "image"}
        ref = self.store.media.house_path("1-2059", "a.jpg")
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_bytes(b"ref")
        self.store.upsert_house(make_house(media=[a]), operator="A(iPhone)")
        orphan = self.store.media.house_path("1-2059", "orphan.jpg")
        orphan.write_bytes(b"orphan")
        res = self.store.list_orphan_media(min_age_seconds=0)
        keys = [f["objectKey"] for f in res["files"]]
        self.assertIn("houses/1-2059/orphan.jpg", keys)
        deleted = self.store.delete_orphan_media(
            ["houses/1-2059/orphan.jpg", "houses/1-2059/a.jpg"], min_age_seconds=0)
        self.assertIn("houses/1-2059/orphan.jpg", deleted["deleted"])
        # 被 media_refs 引用的 a.jpg 必须跳过
        skipped = [x["objectKey"] for x in deleted["skipped"]]
        self.assertIn("houses/1-2059/a.jpg", skipped)
        self.assertTrue(ref.exists())

    def test_soft_delete_and_restore(self):
        self.store.upsert_house(make_house(), operator="涛(iPhone)")
        d = self.store.set_deleted("1-2059", True, "涛(iPhone)")
        self.assertTrue(d["isDeleted"])
        # 默认列表不含已删
        self.assertEqual(self.store.list_houses()["count"], 0)
        self.assertEqual(self.store.list_houses(include_deleted=True)["count"], 1)
        r = self.store.set_deleted("1-2059", False, "涛(iPhone)")
        self.assertFalse(r["isDeleted"])
        self.assertEqual(self.store.list_houses()["count"], 1)

    def test_hard_delete_cascades(self):
        media = [{"objectKey": "houses/1-2059/a.jpg", "fileName": "a.jpg", "kind": "image"}]
        self.store.media.house_path("1-2059", "a.jpg").parent.mkdir(parents=True, exist_ok=True)
        self.store.media.house_path("1-2059", "a.jpg").write_bytes(b"a")
        self.store.upsert_house(make_house(media=media), operator="涛(iPhone)")
        # 改一次价产生账本事件与字段变更
        self.store.upsert_house(make_house(price=1200), operator="涛(iPhone)",
                                expected_revision=1)
        self.assertIsNotNone(self.store.get_house("1-2059"))
        before_outbox = len(self.store.pending_outbox())
        result = self.store.hard_delete("1-2059", "涛(iPhone)")
        self.assertTrue(result["hardDelete"])
        # 房源、媒体引用、账本事件与字段变更全部物理移除
        self.assertIsNone(self.store.get_house("1-2059"))
        self.assertEqual(self.store.list_houses()["count"], 0)
        self.assertEqual(self.store.ledger("1-2059"), [])
        self.assertEqual(self.store._conn.execute(
            "SELECT COUNT(*) FROM media_refs WHERE room_key=?",
            ("1-2059",)).fetchone()[0], 0)
        self.assertEqual(self.store._conn.execute(
            "SELECT COUNT(*) FROM field_changes WHERE event_id IN "
            "(SELECT id FROM ledger_events WHERE room_key=?)",
            ("1-2059",)).fetchone()[0], 0)
        # outbox 仍写一条删除事件，供其他接入设备同步本地删除
        self.assertEqual(len(self.store.pending_outbox()), before_outbox + 1)

    def test_edit_after_hard_delete_does_not_resurrect(self):
        self.store.upsert_house(make_house(), operator="A")
        self.store.hard_delete("1-2059", "B")
        # 另一台离线设备仍拿旧修订号提交编辑：必须报冲突，不能插回新房源
        with self.assertRaises(hs_mod.RevisionConflict):
            self.store.upsert_house(make_house(price=999), operator="A",
                                   expected_revision=1)
        self.assertIsNone(self.store.get_house("1-2059"))

    def test_hard_delete_prunes_multi_room_share(self):
        """合集/公开选房分享里也要摘掉已删房号，摘空后整条删除。"""
        self.store.upsert_house(make_house("1-2059"), operator="A")
        self.store.upsert_house(make_house("1-1001"), operator="A")
        rec = self.store.share_records_add(
            "", "wechat", "合集", "A", kind="collection",
            room_keys=["1-2059", "1-1001"])
        self.store.register_share_asset(int(rec["id"]), "shares/cover.jpg")
        self.store.hard_delete("1-2059", "A")
        left = self.store.share_record_get(int(rec["id"]))
        self.assertIsNotNone(left)
        self.assertEqual(left["roomKeys"], ["1-1001"])
        self.store.hard_delete("1-1001", "A")
        self.assertIsNone(self.store.share_record_get(int(rec["id"])))

    def test_hard_delete_is_idempotent(self):
        self.store.upsert_house(make_house(), operator="A")
        self.assertTrue(self.store.hard_delete("1-2059", "A")["hardDelete"])
        second = self.store.hard_delete("1-2059", "B")
        self.assertTrue(second["hardDelete"])
        self.assertTrue(second.get("alreadyDeleted"))

    def test_reimport_after_hard_delete_starts_fresh(self):
        """删干净后重新录同房号，必须当作全新房源，不继承旧账本/墓碑。"""
        self.store.upsert_house(make_house(price=1100), operator="A")
        old_rev = self.store.get_house("1-2059")["revision"]
        self.store.hard_delete("1-2059", "A")
        doc = self.store.upsert_house(make_house(price=1300), operator="B")
        self.assertEqual(doc["price"], 1300)
        self.assertGreater(doc["revision"], old_rev)
        self.assertEqual(len(self.store.ledger("1-2059")), 1)
        self.assertEqual(self.store.ledger("1-2059")[0]["action"], "新增房源")
        left = self.store._conn.execute(
            "SELECT COUNT(*) FROM house_tombstones WHERE room_key=?",
            ("1-2059",)).fetchone()[0]
        self.assertEqual(left, 0)

    def test_incremental_since(self):
        self.store.upsert_house(make_house("1-2059"), operator="涛(iPhone)")
        self.store.media.house_path("2-1418", "a.jpg").parent.mkdir(parents=True, exist_ok=True)
        self.store.media.house_path("2-1418", "a.jpg").write_bytes(b"a")
        self.store.upsert_house(make_house("2-1418", tower=2, media=[{"objectKey": "houses/2-1418/a.jpg",
                                                              "fileName": "a.jpg",
                                                              "kind": "image"}]),
                               operator="涛(iPhone)")
        r = self.store.list_houses(since=1)
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["houses"][0]["roomKey"], "2-1418")
        self.assertEqual(r["houses"][0]["media"][0]["objectKey"], "houses/2-1418/a.jpg")

    def test_stats(self):
        self.store.upsert_house(make_house("1-2059"), operator="涛(iPhone)")
        self.store.upsert_house(make_house("2-1418", tower=2), operator="涛(iPhone)")
        s = self.store.stats()
        self.assertEqual(s["total"], 2)
        self.assertEqual(s["tower1"], 1)
        self.assertEqual(s["tower2"], 1)

    def test_import_house_preserves_fields_no_outbox(self):
        payload = {
            "roomKey": "1-1004", "roomNo": "1004", "tower": 1,
            "landlord": "业主", "layout": "复式", "price": 1500,
            "password": "", "remark": "全屋定制", "status": "rented",
            "updatedBy": "pc端", "updatedAt": "2026-11-01T10:00:00+08:00",
            "media": [{"objectKey": "houses/1-1004/a.jpg", "fileName": "a.jpg",
                       "kind": "image"}]}
        self.store.media.house_path("1-1004", "a.jpg").parent.mkdir(parents=True, exist_ok=True)
        self.store.media.house_path("1-1004", "a.jpg").write_bytes(b"a")
        events = [{"id": "EV-1", "ts": "2026-11-01T10:00:00+08:00",
                   "operator": "pc端", "action": "新增房源", "detail": "",
                   "fieldChanges": [{"field": "price", "oldValue": "0",
                                      "newValue": "1500"}]}]
        doc = self.store.import_house(payload, ledger_events=events)
        self.assertEqual(doc["updatedBy"], "pc端")
        self.assertTrue(doc["updatedAt"].startswith("2026-11-01"))
        self.assertEqual(doc["media"][0]["fileName"], "a.jpg")
        led = self.store.ledger("1-1004")
        self.assertEqual(len(led), 1)
        self.assertTrue(led[0]["migrated"])
        self.assertEqual(led[0]["fieldChanges"][0]["newValue"], "1500")
        # 存量迁移不产生待投递广播
        self.assertEqual(len(self.store.pending_outbox()), 0)

    def test_import_house_idempotent(self):
        payload = {"roomKey": "1-1004", "roomNo": "1004", "tower": 1,
                   "price": 1500, "status": "available", "media": []}
        events = [{"id": "EV-1", "ts": "2026-11-01T10:00:00+08:00",
                   "operator": "pc端", "action": "新增房源", "detail": "",
                   "fieldChanges": [{"field": "price", "oldValue": "0",
                                      "newValue": "1500"}]}]
        first = self.store.import_house(payload, ledger_events=events)
        self.store.import_house(payload, ledger_events=events)
        led = self.store.ledger("1-1004")
        self.assertEqual(len(led), 1)  # 账本事件不重复
        self.assertEqual(len(led[0]["fieldChanges"]), 1)  # 字段变更不重复
        again = self.store.get_house("1-1004")
        self.assertEqual(again["revision"], first["revision"])  # 修订号不推进

    def test_import_house_dedupes_media_refs(self):
        dup = {"objectKey": "houses/1-1004/a.jpg", "fileName": "a.jpg", "kind": "image"}
        self.store.media.house_path("1-1004", "a.jpg").parent.mkdir(parents=True, exist_ok=True)
        self.store.media.house_path("1-1004", "a.jpg").write_bytes(b"a")
        payload = {"roomKey": "1-1004", "tower": 1, "price": 1500,
                   "status": "available", "media": [dup, dict(dup)]}
        doc = self.store.import_house(payload)
        self.assertEqual(len(doc["media"]), 1)

    def test_status_only_update_records_switch_action_once(self):
        """v1.2：只改状态时服务端只落一条「切换状态」，不再要客户端预写一条。"""
        self.store.upsert_house(make_house(), operator="康(iPhone)")
        self.store.upsert_house(make_house(status="rented"), operator="康(iPhone)",
                                expected_revision=1)
        led = self.store.ledger("1-2059")
        self.assertEqual([e["action"] for e in led], ["切换状态", "新增房源"])
        self.assertEqual(sum(1 for e in led if e["action"] == "切换状态"), 1)
        self.assertEqual(len(led), 2)

    def test_append_ledger_event_writes_and_dedupes(self):
        self.store.upsert_house(make_house(), operator="涛(iPhone)")
        before_outbox = len(self.store.pending_outbox())
        ev = {"id": "LED-1", "ts": "2026-11-26T12:00:00+08:00",
              "action": "编辑保存", "detail": "租金调整",
              "fieldChanges": [{"field": "price", "oldValue": "1000",
                                "newValue": "1100"}]}
        res = self.store.append_ledger_event("1-2059", ev, operator="涛(iPhone)")
        self.assertFalse(res["deduplicated"])
        led = self.store.ledger("1-2059")
        self.assertEqual(len(led), 2)
        self.assertFalse(led[0]["migrated"])
        self.assertEqual(led[0]["action"], "编辑保存")
        self.assertEqual(led[0]["operator"], "涛(iPhone)")
        self.assertEqual(led[0]["fieldChanges"][0]["newValue"], "1100")
        # 同 id 重复追加：幂等去重，不进 outbox
        again = self.store.append_ledger_event("1-2059", ev, operator="涛(iPhone)")
        self.assertTrue(again["deduplicated"])
        self.assertEqual(len(self.store.ledger("1-2059")), 2)
        self.assertEqual(len(self.store.pending_outbox()), before_outbox)

    def test_append_media_ledger_requires_uploaded_media(self):
        """新增视频/图片账本事件必须在对应媒体已经落库后才能接收。

        旧客户端上传大视频前就写「新增视频」；传输中断时账本有记录、media_refs
        为空，后台看不到视频。这里拒绝没有媒体引用的假成功事件。
        """
        self.store.upsert_house(make_house(), operator="涛(iPhone)")
        with self.assertRaises(ValueError):
            self.store.append_ledger_event(
                "1-2059", {"id": "LED-V0", "action": "新增视频", "detail": "新增视频 1 个"},
                operator="涛(iPhone)")

        self.store.media.save_house_media("1-2059", "a.jpg", b"a")
        image = {"objectKey": "houses/1-2059/a.jpg", "fileName": "a.jpg", "kind": "image"}
        self.store.upsert_house(make_house(media=[image]), operator="涛(iPhone)")
        with self.assertRaises(ValueError):
            self.store.append_ledger_event(
                "1-2059", {"id": "LED-V1", "action": "新增视频", "detail": "新增视频 1 个"},
                operator="涛(iPhone)")
        self.store.append_ledger_event(
            "1-2059", {"id": "LED-I1", "action": "新增图片", "detail": "新增图片 1 个"},
            operator="涛(iPhone)")

        self.store.media.save_house_media("1-2059", "v.mp4", b"v")
        video = {"objectKey": "houses/1-2059/v.mp4", "fileName": "v.mp4", "kind": "video"}
        self.store.upsert_house(make_house(media=[image, video]), operator="涛(iPhone)")
        res = self.store.append_ledger_event(
            "1-2059", {"id": "LED-V2", "action": "新增视频", "detail": "新增视频 1 个"},
            operator="涛(iPhone)")
        self.assertFalse(res["deduplicated"])
        self.assertTrue(any(e["action"] == "新增视频" for e in self.store.ledger("1-2059")))

    def test_append_ledger_event_auto_id(self):
        self.store.upsert_house(make_house(), operator="涛(iPhone)")
        res = self.store.append_ledger_event("1-2059", {"action": "补齐媒体"},
                                             operator="明")
        self.assertTrue(res["id"])
        led = self.store.ledger("1-2059")
        self.assertEqual(len(led), 2)
        self.assertEqual(led[0]["detail"], "")


class BroadcastTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hub = nh.HubRuntime(
            str(Path(self.tmp.name) / "notify.json"),
            config={"bark_base": "http://x", "enroll_code": "secret"},
            sender=FakeSender())
        # 两个用户、各两台设备
        self.v1, _ = self.hub.register(code="secret", token="", username="涛",
                                       bark_key="https://x/keykeykey0001",
                                       device_name="iPhone")
        self.t1 = self.v1["token"]
        self.hub.register(code="", token=self.t1, username="涛",
                          bark_key="https://x/keykeykey0002", device_name="iPad")
        self.v2, _ = self.hub.register(code="secret", token="", username="明",
                                       bark_key="https://x/keykeykey0003")
        self.t2 = self.v2["token"]
        self.hub.register(code="", token=self.t2, username="明",
                          bark_key="https://x/keykeykey0004")

    def tearDown(self):
        self.tmp.cleanup()

    def test_broadcast_all_devices(self):
        res = self.hub.broadcast("house", "编辑保存", "房源变更 · 1-2059",
                                 "涛(iPhone) 租金 1100→1200")
        self.assertEqual(res["total"], 4)
        self.assertEqual(res["sent"], 4)
        self.assertEqual(res["users"], 2)

    def test_broadcast_excludes_origin_device(self):
        origin = self.v1["devices"][0]["deviceId"]
        res = self.hub.broadcast("house", "编辑保存", "t", "b",
                                 exclude_device_id=origin)
        # 发起设备被跳过，其余 3 台收到
        self.assertEqual(res["total"], 3)
        pushed = {c[0] for c in self.hub._sender.calls}
        self.assertNotIn(self.v1["devices"][0]["keyMasked"], pushed)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class IncrementalSyncTests(unittest.TestCase):
    """b41：增量 since / 墓碑 / 改号旧号清理。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "house.db"
        self.store = hs_mod.HouseStore(self.db)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_since_only_returns_newer_and_tombstone_on_delete(self):
        a = self.store.upsert_house(make_house("1-1001"), operator="涛(iPhone)")
        b = self.store.upsert_house(make_house("1-1002"), operator="涛(iPhone)")
        self.assertGreaterEqual(b["revision"], a["revision"] + 1)
        page = self.store.list_houses(since=a["revision"])
        self.assertEqual([h["roomKey"] for h in page["houses"]], ["1-1002"])
        self.assertEqual(page["topRevision"], b["revision"])
        self.store.hard_delete("1-1001", operator="涛(iPhone)", origin_device_id="dev")
        after = self.store.list_houses(since=b["revision"])
        self.assertEqual([x["roomKey"] for x in after["deleted"]], ["1-1001"])
        self.assertEqual(after["deletedTotal"], 1)

    def test_deleted_only_tombstone_page(self):
        self.store.upsert_house(make_house("1-1003"), operator="涛(iPhone)")
        self.store.hard_delete("1-1003", operator="涛(iPhone)", origin_device_id="dev")
        out = self.store.list_houses(deleted_only=True)
        self.assertEqual([x["roomKey"] for x in out["deleted"]], ["1-1003"])
        self.assertEqual(out["houses"], [])

    def test_move_writes_old_room_tombstone(self):
        self.store.upsert_house(make_house("1-1004"), operator="涛(iPhone)")
        top = self.store.list_houses()["topRevision"]
        moved = self.store.move_house("1-1004", make_house("2-1004", tower=2),
                                      operator="涛(iPhone)", origin_device_id="dev")
        self.assertEqual(moved["roomKey"], "2-1004")
        self.assertIsNone(self.store.get_house("1-1004"))
        out = self.store.list_houses(since=top)
        self.assertIn("1-1004", [x["roomKey"] for x in out["deleted"]])
        self.assertIn("2-1004", [h["roomKey"] for h in out["houses"]])

    def test_changes_summary_has_no_password_or_media(self):
        media = [{"objectKey": "houses/1-1005/a.jpg",
                  "fileName": "a.jpg", "kind": "image"}]
        self.store.media.house_path("1-1005", "a.jpg").parent.mkdir(parents=True, exist_ok=True)
        self.store.media.house_path("1-1005", "a.jpg").write_bytes(b"a")
        payload = make_house("1-1005", media=media)
        payload["password"] = "20232131"
        self.store.upsert_house(payload, operator="涛(iPhone)")
        out = self.store.changes(since=0)
        self.assertFalse(out["resetRequired"])
        self.assertTrue(out["complete"])
        item = out["houses"][0]
        self.assertEqual(item["roomKey"], "1-1005")
        self.assertGreaterEqual(item["revision"], 1)
        self.assertEqual(item["mediaCount"], 1)
        self.assertNotIn("password", item)
        self.assertNotIn("media", item)
        self.assertNotIn("20232131", repr(out))

    def test_changes_pagination_and_tombstone(self):
        for i in range(5):
            self.store.upsert_house(make_house(f"1-11{i:02d}"), operator="涛(iPhone)")
        first = self.store.changes(since=0, limit=2)
        self.assertFalse(first["complete"])
        self.assertEqual(len(first["houses"]), 2)
        self.assertTrue(first["nextCursor"])
        second = self.store.changes(since=0, until=first["topRevision"],
                                    cursor=first["nextCursor"], limit=2)
        self.assertEqual(len(second["houses"]), 2)
        seen = {h["roomKey"] for h in first["houses"] + second["houses"]}
        self.assertEqual(len(seen), 4)
        self.store.hard_delete("1-1100", operator="涛(iPhone)", origin_device_id="dev")
        out = self.store.changes(since=0)
        self.assertIn("1-1100", [x["roomKey"] for x in out["deleted"]])

    def test_keys_snapshot_is_light_and_complete(self):
        a = self.store.upsert_house(make_house("1-1201"), operator="涛(iPhone)")
        self.store.upsert_house(make_house("2-1202", tower=2), operator="涛(iPhone)")
        out = self.store.keys_snapshot()
        self.assertEqual(out["count"], 2)
        keys = {h["roomKey"]: h for h in out["houses"]}
        self.assertIn("1-1201", keys)
        self.assertIn("2-1202", keys)
        self.assertEqual(keys["1-1201"]["revision"], a["revision"])
        self.assertNotIn("password", keys["1-1201"])
        self.assertNotIn("media", keys["1-1201"])

    def test_keys_snapshot_pagination_walks_all_and_reports_complete(self):
        for i in range(5):
            self.store.upsert_house(make_house(f"1-12{i:02d}"), operator="涛(iPhone)")
        seen = []
        cursor = None
        pages = 0
        while True:
            out = self.store.keys_snapshot(limit=2, cursor=cursor)
            pages += 1
            seen.extend(h["roomKey"] for h in out["houses"])
            self.assertLessEqual(len(out["houses"]), 2)
            if out["complete"]:
                self.assertEqual(out["nextCursor"], "")
                break
            self.assertTrue(out["nextCursor"])
            cursor = out["nextCursor"]
        self.assertEqual(sorted(seen), [f"1-12{i:02d}" for i in range(5)])
        self.assertGreaterEqual(pages, 3)

    def test_keys_snapshot_bad_cursor_is_value_error(self):
        self.store.upsert_house(make_house("1-1250"), operator="涛(iPhone)")
        with self.assertRaises(ValueError):
            self.store.keys_snapshot(limit=1, cursor="not-a-cursor")

    def test_same_room_create_merges_when_true_create(self):
        first = make_house("1-1260", price=1000, landlord="康")
        first["houseUid"] = "uid-first"
        saved = self.store.upsert_house(first, operator="康(iPhone)", create_only=True)
        second = make_house("1-1260", price=1200, landlord="业主")
        second["houseUid"] = "uid-second"
        merged = self.store.upsert_house(second, operator="业主(iPhone)",
                                         create_only=True, merge_duplicate=True)
        self.assertTrue(merged.get("mergedDuplicate"))
        self.assertEqual(merged["houseUid"], saved["houseUid"])
        self.assertEqual(merged["price"], 1000)  # 服务器已有值优先
        self.assertIn("租金", merged.get("mergeSummary", ""))

    def test_same_room_edit_with_other_uid_still_stale(self):
        first = make_house("1-1261")
        first["houseUid"] = "uid-first"
        self.store.upsert_house(first, operator="康(iPhone)", create_only=True)
        second = make_house("1-1261")
        second["houseUid"] = "uid-second"
        with self.assertRaises(hs_mod.StaleHouse):
            self.store.upsert_house(second, operator="业主(iPhone)",
                                    create_only=True, merge_duplicate=True,
                                    expected_revision=1)

    def test_hard_delete_force_skips_revision_but_not_uid(self):
        first = make_house("1-1270")
        first["houseUid"] = "uid-1270"
        saved = self.store.upsert_house(first, operator="康(iPhone)", create_only=True)
        self.store.upsert_house(make_house("1-1270", price=1200),
                                operator="业主(iPhone)",
                                expected_revision=saved["revision"])
        with self.assertRaises(hs_mod.RevisionConflict):
            self.store.hard_delete("1-1270", operator="康(iPhone)",
                                   expected_house_uid="uid-1270",
                                   expected_revision=saved["revision"])
        with self.assertRaises(hs_mod.StaleHouse):
            self.store.hard_delete("1-1270", operator="康(iPhone)",
                                   expected_house_uid="uid-other",
                                   force=True)
        out = self.store.hard_delete("1-1270", operator="康(iPhone)",
                                     expected_house_uid="uid-1270",
                                     expected_revision=saved["revision"],
                                     force=True)
        self.assertTrue(out.get("hardDelete"))
        self.assertIsNone(self.store.get_house("1-1270"))

    def test_invalid_media_sort_order_rolls_back_before_any_dml(self):
        saved = self.store.upsert_house(make_house("1-1280", price=1000),
                                        operator="康(iPhone)")
        before = self.store.get_house("1-1280")
        bad = make_house("1-1280", price=2000, media=[
            {"objectKey": "", "fileName": "", "kind": "image", "sortOrder": "abc"}
        ])
        with self.assertRaises(ValueError):
            self.store.upsert_house(bad, operator="康(iPhone)",
                                    expected_revision=saved["revision"])
        after = self.store.get_house("1-1280")
        self.assertEqual(after["revision"], before["revision"])
        self.assertEqual(after["price"], 1000)
        self.assertEqual(len(after.get("media", [])), 0)

    def test_changes_reset_required_when_cursor_ahead(self):
        self.store.upsert_house(make_house("1-1301"), operator="涛(iPhone)")
        out = self.store.changes(since=999999)
        self.assertTrue(out["resetRequired"])
        self.assertEqual(out["houses"], [])
        self.assertEqual(out["deleted"], [])


class BackupConsoleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = hs_mod.HouseStore(self.root / "house.db")
        import sys
        sys.path.insert(0, str(HERE.parent / "admin-console"))
        import admin_backup
        self.console = admin_backup.BackupConsole(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_create_list_restore_roundtrip(self):
        self.store.upsert_house(make_house("1-3001"), operator="涛(iPhone)")
        created = self.console.create()
        self.assertTrue(created["ok"])
        name = created["item"]["name"]
        listing = self.console.list()
        self.assertIn(name, [x["name"] for x in listing["items"]])
        stats = listing["items"][0]["stats"]["tables"]
        self.assertEqual(stats.get("houses"), 1)
        # 再写一套后还原备份，房源应回到 1 套
        self.store.upsert_house(make_house("1-3002"), operator="涛(iPhone)")
        self.assertEqual(len(self.store.list_houses()["houses"]), 2)
        res = self.console.restore(name, actor="涛")
        self.assertTrue(res["ok"])
        self.assertEqual(len(self.store.list_houses()["houses"]), 1)
        self.assertTrue((self.console.dir / res["safety"]).exists())
