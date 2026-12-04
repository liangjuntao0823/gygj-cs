#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.66 双账号共管专项：代际 UID、稳定分页、媒体墓碑、改号分享失效、重复合并。"""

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


if __name__ == "__main__":
    unittest.main()
