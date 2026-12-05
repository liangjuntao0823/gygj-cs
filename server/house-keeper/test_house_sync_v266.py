#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.66 双账号共管专项：代际 UID、稳定分页、媒体墓碑、改号分享失效、重复合并。"""

import base64
import json
import tempfile
import unittest
from pathlib import Path

import house_store as hs


def house(room_key="1-501", price=1000, media=None, uid=None):
    doc = {"roomKey": room_key, "roomNo": room_key, "tower": 1, "landlord": "康",
           "layout": "单间", "price": price, "password": "", "remark": "",
           "status": "available", "media": media or []}
    if uid is not None:
        doc["houseUid"] = uid
    return doc


class HouseSyncV266Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = hs.HouseStore(Path(self.tmp.name) / "house.db",
                                   media_root=Path(self.tmp.name) / "media")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_house_uid_is_stable_and_old_generation_is_stale(self):
        first = self.store.upsert_house(house("1-501", price=1000), operator="A")
        uid1 = first["houseUid"]
        self.assertTrue(uid1)
        # 编辑同一代：uid 不变
        second = self.store.upsert_house(house("1-501", price=1100, uid=uid1),
                                        operator="B", expected_revision=first["revision"])
        self.assertEqual(second["houseUid"], uid1)
        # A 硬删后 B 重录同房号：新代必须换新 uid
        self.store.hard_delete("1-501", operator="A", expected_house_uid=uid1)
        third = self.store.upsert_house(house("1-501", price=1200), operator="B")
        self.assertNotEqual(third["houseUid"], uid1)
        # A 的旧页面带旧 uid 再编辑/删除/改号/追加账本/传媒体：全部拒绝
        with self.assertRaises(hs.StaleHouse):
            self.store.upsert_house(house("1-501", price=900, uid=uid1), operator="A")
        with self.assertRaises(hs.StaleHouse):
            self.store.hard_delete("1-501", operator="A", expected_house_uid=uid1)
        with self.assertRaises(hs.StaleHouse):
            self.store.set_deleted("1-501", True, operator="A",
                                   expected_house_uid=uid1)
        with self.assertRaises(hs.StaleHouse):
            self.store.move_house("1-501", house("1-502", uid=uid1), operator="A",
                                  expected_house_uid=uid1, force=True)
        with self.assertRaises(hs.StaleHouse):
            self.store.append_ledger_event("1-501", {"id": "ev_old", "ts": "2026-01-01T00:00:00+08:00",
                                                     "operator": "A", "action": "测试"},
                                           expected_house_uid=uid1)
        with self.assertRaises(hs.StaleHouse):
            self.store.save_media_upload("1-501", "x.jpg", __import__("io").BytesIO(b"x"), 1,
                                         expected_house_uid=uid1)
        with self.assertRaises(hs.StaleHouse):
            self.store.delete_media_ref_and_file("1-501", "x.jpg", house_uid=uid1)
        # 新房源没有被旧页面误删/误改
        self.assertEqual(self.store.get_house("1-501")["price"], 1200)

    def test_keyset_snapshot_does_not_skip_when_read_row_deleted(self):
        for key in ("1-101", "1-102", "1-103", "1-104"):
            self.store.upsert_house(house(key), operator="A")
        top = self.store.top_revision()
        p1 = self.store.list_houses(limit=2, until=top)
        self.assertEqual([h["roomKey"] for h in p1["houses"]], ["1-101", "1-102"])
        self.assertTrue(p1["hasMore"])
        # 已读的第一条在翻页期间被删；旧 offset 分页会跳过 1-103
        self.store.hard_delete("1-101", operator="B")
        p2 = self.store.list_houses(limit=2, until=top, cursor=p1["nextCursor"])
        self.assertEqual([h["roomKey"] for h in p2["houses"]], ["1-103", "1-104"])
        self.assertEqual(p2["total"], 3)  # 快照总数（1-101 已删），不是“本页剩余数”
        self.assertFalse(p2["hasMore"])

    def test_media_tombstone_blocks_old_snapshot_resurrection(self):
        self.store.media.save_house_media("1-501", "p.jpg", b"p")
        self.store.media.save_house_media("1-501", "y.jpg", b"y")
        media = [{"objectKey": "houses/1-501/p.jpg", "fileName": "p.jpg", "kind": "image"}]
        self.store.upsert_house(house("1-501", media=media), operator="A")
        old = self.store.get_house("1-501")
        self.store.delete_media_ref_and_file("1-501", "p.jpg", house_uid=old["houseUid"],
                                             expected_revision=old["revision"], operator="A")
        # B 的 base 还是删图之前：提交 p.jpg + y.jpg，p 不能复活
        doc = self.store.upsert_house(
            {**house("1-501", media=[
                {"objectKey": "houses/1-501/p.jpg", "fileName": "p.jpg", "kind": "image"},
                {"objectKey": "houses/1-501/y.jpg", "fileName": "y.jpg", "kind": "image"},
            ], uid=old["houseUid"]),
             "base": {"price": old["price"]},
             "baseRevision": old["revision"],
             "changed": []},
            operator="B")
        self.assertEqual([m["fileName"] for m in doc["media"]], ["y.jpg"])

    def test_move_revokes_single_share_and_keeps_uid(self):
        doc = self.store.upsert_house(house("1-501"), operator="A")
        share = self.store.share_records_add("1-501", "微信", "测试房源", "A",
                                             kind="single", token="tok-old",
                                             url="https://example/tok-old")
        self.assertFalse(share["revoked"])
        moved = self.store.move_house("1-501", house("1-502"), operator="A",
                                      expected_house_uid=doc["houseUid"],
                                      expected_revision=doc["revision"], force=True)
        self.assertEqual(moved["houseUid"], doc["houseUid"])
        self.assertTrue(self.store.share_record_get(share["id"])["revoked"])
        self.assertIsNone(self.store.public_single("1-501"))

    def test_duplicate_create_merges_with_server_priority(self):
        first = self.store.upsert_house(house("1-501", price=1000), operator="A")
        merged = self.store.upsert_house(house("1-501", price=900), operator="B",
                                         create_only=True, merge_duplicate=True)
        self.assertEqual(merged["price"], 1000)
        self.assertEqual(merged["houseUid"], first["houseUid"])
        self.assertTrue(merged.get("mergedDuplicate"))
        # 真新建（没有 base/revision）即使本机 uid 不同，也按“撞房号”合并，不算代际冲突。
        merged_new = self.store.upsert_house(
            house("1-501", price=800, uid="new-generation"), operator="C",
            create_only=True, merge_duplicate=True)
        self.assertEqual(merged_new["houseUid"], first["houseUid"])
        self.assertEqual(merged_new["price"], 1000)
        self.assertTrue(merged_new.get("mergedDuplicate"))
        # 旧页面带 base/revision 来提交，才是真正的跨代编辑，必须拒绝。
        stale = house("1-501", price=700, uid="old-generation")
        stale["base"] = {"price": 1000}
        stale["baseRevision"] = first["revision"]
        with self.assertRaises(hs.StaleHouse):
            self.store.upsert_house(stale, operator="A",
                                    create_only=True, merge_duplicate=True)


    # ------------------------------------------------------------------
    # b82 P0：keys 快照 with until
    # ------------------------------------------------------------------
    def test_keys_snapshot_until_hides_later_writes_on_every_page(self):
        for key in ("1-101", "1-102", "1-103", "1-104"):
            self.store.upsert_house(house(key), operator="A")
        first = self.store.keys_snapshot(limit=2)
        until = first["topRevision"]
        self.assertFalse(first["complete"])
        # 翻页期间另一台设备新增一套：它的 revision > until，整个快照都不能出现
        self.store.upsert_house(house("1-999"), operator="B")
        seen = [h["roomKey"] for h in first["houses"]]
        cursor = first["nextCursor"]
        pages = 1
        while cursor:
            page = self.store.keys_snapshot(limit=2, cursor=cursor)
            self.assertEqual(page["topRevision"], until)
            seen.extend(h["roomKey"] for h in page["houses"])
            cursor = page["nextCursor"]
            pages += 1
            self.assertLess(pages, 10)
        self.assertEqual(sorted(seen), ["1-101", "1-102", "1-103", "1-104"])
        self.assertNotIn("1-999", seen)
        # 新开一轮快照能看到它
        fresh = self.store.keys_snapshot(limit=10)
        self.assertIn("1-999", [h["roomKey"] for h in fresh["houses"]])

    def test_keys_snapshot_accepts_legacy_three_element_cursor(self):
        for key in ("1-101", "1-102", "1-103"):
            self.store.upsert_house(house(key), operator="A")
        first = self.store.keys_snapshot(limit=2)
        raw = json.loads(base64.urlsafe_b64decode(
            first["nextCursor"] + "=" * (-len(first["nextCursor"]) % 4)))
        self.assertEqual(len(raw), 4)
        legacy = base64.urlsafe_b64encode(
            json.dumps(raw[:3]).encode("utf-8")).decode("ascii").rstrip("=")
        page = self.store.keys_snapshot(limit=2, cursor=legacy)
        self.assertEqual(page["topRevision"], self.store.top_revision())
        self.assertTrue(page["houses"])

    # ------------------------------------------------------------------
    # b82 P0：notifyScope=none 不写 outbox
    # ------------------------------------------------------------------
    def test_notify_scope_none_writes_no_outbox_but_keeps_ledger(self):
        doc = self.store.upsert_house(house("1-501"), operator="A",
                                      notify_scope="none")
        self.assertEqual(self.store.pending_outbox(), [])
        # 账本、revision 照旧，审计不静默
        self.assertGreater(doc["revision"], 0)
        events = self.store.ledger("1-501")
        self.assertEqual(events[0]["action"], "新增房源")
        # 更新同样不写
        self.store.upsert_house(house("1-501", price=1200), operator="B",
                                notify_scope="none", expected_revision=doc["revision"])
        self.assertEqual(self.store.pending_outbox(), [])

    def test_prune_history_removes_skipped_outbox(self):
        self.store.upsert_house(house("1-501"), operator="A")
        item = self.store.pending_outbox()[0]
        self.store.mark_outbox(item["id"], "skipped")
        self.store._conn.execute(
            "UPDATE outbox SET created_at=? WHERE id=?",
            ("2020-01-01T00:00:00+08:00", item["id"]))
        self.store._conn.commit()
        removed = self.store.prune_history(outbox_days=30)
        self.assertGreaterEqual(removed["outbox"], 1)
        self.assertEqual(self.store._conn.execute(
            "SELECT COUNT(*) c FROM outbox").fetchone()["c"], 0)

    # ------------------------------------------------------------------
    # b82 P0：合并摘要拆“服务器保留 / 本机补齐”
    # ------------------------------------------------------------------
    def test_merge_summary_separates_kept_and_filled(self):
        self.store.upsert_house(house("1-501", price=1000), operator="A")
        local = house("1-501", price=1200)
        local["remark"] = "全屋定制"
        merged = self.store.upsert_house(
            local, operator="B", create_only=True, merge_duplicate=True)
        summary = merged["mergeSummary"]
        self.assertTrue(merged["mergedDuplicate"])
        self.assertIn("服务器保留", summary)
        self.assertIn("租金", summary)
        self.assertIn("本机补齐", summary)
        self.assertIn("备注", summary)
        self.assertEqual(merged["price"], 1000)
        self.assertEqual(merged["remark"], "全屋定制")


if __name__ == "__main__":
    unittest.main()
