#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""b37 房源服务端专项：字段冲突、原子改号、媒体幂等/删引用、分页、审计。"""

import io
import tempfile
import unittest
from pathlib import Path

import house_store as hs


def house(room_key="1-2059", price=1000, media=None):
    return {"roomKey": room_key, "roomNo": room_key, "tower": 1, "landlord": "康",
            "layout": "单间", "price": price, "password": "", "remark": "",
            "status": "available", "media": media or []}


class B37StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = hs.HouseStore(Path(self.tmp.name) / "house.db",
                                   media_root=Path(self.tmp.name) / "media")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_field_conflict_detail_and_force(self):
        doc = self.store.upsert_house(house(price=1000), operator="康")
        base = {"price": 1000, "landlord": "康"}
        # 设备 A 基于 1000 改成 1200：服务器没改，接受
        doc2 = self.store.upsert_house(
            {**house(price=1200), "base": base, "changed": ["price"]},
            operator="A")
        self.assertEqual(doc2["price"], 1200)
        # 设备 B 仍基于 1000 改成 1500：同字段被 A 改过，应返回明细
        with self.assertRaises(hs.FieldConflict) as cm:
            self.store.upsert_house(
                {**house(price=1500), "base": base, "changed": ["price"]},
                operator="B")
        c = cm.exception.conflicts[0]
        self.assertEqual(c["field"], "price")
        self.assertEqual(c["server"], "1200")
        self.assertEqual(c["client"], "1500")
        self.assertEqual(c["serverOperator"], "A")
        self.assertTrue(c["serverUpdatedAt"])
        # force=True 才允许覆盖
        doc3 = self.store.upsert_house(
            {**house(price=1500), "base": base, "changed": ["price"]},
            operator="B", force=True)
        self.assertEqual(doc3["price"], 1500)
        # 审计表保留每次字段变化
        audit = self.store.audit_log("1-2059", limit=10)
        self.assertTrue(any(a["field"] == "price" and a["newValue"] == "1500" for a in audit))

    def test_move_is_atomic_and_keeps_history_media(self):
        self.store.media.save_house_media("1-2059", "a.jpg", b"img")
        media = [{"objectKey": "houses/1-2059/a.jpg", "fileName": "a.jpg", "kind": "image"}]
        self.store.upsert_house(house(media=media), operator="康")
        old = self.store.get_house("1-2059")
        new = self.store.move_house("1-2059", house("1-2060", price=1000), operator="康",
                                    expected_revision=old["revision"], force=True)
        self.assertEqual(new["roomKey"], "1-2060")
        self.assertIsNone(self.store.get_house("1-2059"))
        self.assertIsNotNone(self.store.get_house("1-2060"))
        self.assertTrue((Path(self.tmp.name) / "media/houses/1-2060/a.jpg").is_file())
        self.assertFalse((Path(self.tmp.name) / "media/houses/1-2059").exists())
        self.assertEqual(new["media"][0]["objectKey"], "houses/1-2060/a.jpg")
        self.assertTrue(self.store.ledger("1-2060"))

    def test_move_keeps_audit_history(self):
        self.store.upsert_house(house("1-2059", price=1000), operator="康")
        doc = self.store.upsert_house(
            {**house("1-2059", price=1200), "base": {"price": 1000},
             "changed": ["price"]}, operator="康")
        old = self.store.get_house("1-2059")
        self.store.move_house("1-2059", house("1-2060", price=1200), operator="康",
                              expected_revision=old["revision"], force=True)
        audit = self.store.audit_log("1-2060", limit=50)
        self.assertTrue(any(a["field"] == "price" and a["newValue"] == "1200" for a in audit))
        self.assertTrue(any(a["field"] == "roomKey" and a["oldValue"] == "1-2059" for a in audit))

    def test_move_rejects_stale_revision_and_duplicate(self):
        self.store.upsert_house(house("1-2059"), operator="康")
        self.store.upsert_house(house("1-2060"), operator="康")
        with self.assertRaises(hs.DuplicateHouse):
            self.store.move_house("1-2059", house("1-2060"), operator="康", force=True)
        rev = self.store.get_house("1-2059")["revision"]
        with self.assertRaises(hs.RevisionConflict):
            self.store.move_house("1-2059", house("1-2061"), operator="康",
                                  expected_revision=rev - 1, force=True)
        # 失败不应留下新目录/新行
        self.assertIsNone(self.store.get_house("1-2061"))

    def test_media_sha_dedupe_and_delete_ref_first(self):
        # 客户端声明的 SHA 与实际不符：必须拒绝，且不能留下可被引用的成品
        with self.assertRaises(ValueError):
            self.store.save_media_upload("1-2059", "bad.jpg", io.BytesIO(b"same-bytes"), 10,
                                         sha256="0" * 64)
        r1 = self.store.save_media_upload("1-2059", "a.jpg", io.BytesIO(b"same-bytes"), 10)
        r2 = self.store.save_media_upload("1-2059", "a2.jpg", io.BytesIO(b"same-bytes"), 10)
        self.assertFalse(r1["deduplicated"])
        self.assertTrue(r2["deduplicated"])
        files = list((Path(self.tmp.name) / "media/houses/1-2059").iterdir())
        self.assertEqual(len(files), 1)
        self.store.delete_media_ref_and_file("1-2059", r1["fileName"])
        self.assertFalse((Path(self.tmp.name) / "media/houses/1-2059" /
                          str(r1["fileName"])).exists())

    def test_pagination_and_total(self):
        for i in range(3):
            self.store.upsert_house(house(f"1-20{i}"), operator="康")
        p1 = self.store.list_houses(offset=0, limit=2)
        self.assertEqual(len(p1["houses"]), 2)
        self.assertTrue(p1["hasMore"])
        self.assertEqual(p1["total"], 3)
        p2 = self.store.list_houses(offset=2, limit=2)
        self.assertEqual(len(p2["houses"]), 1)
        self.assertFalse(p2["hasMore"])


if __name__ == "__main__":
    unittest.main()
