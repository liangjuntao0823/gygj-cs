#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全新架构服务端单测：本地磁盘媒体 + 配置/名片/分享记录 + 公开选房。"""

import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import house_store as hs_mod  # noqa: E402


def make_house(room_key="1-2059", price=1100, status="available", layout="单间"):
    return {"roomKey": room_key, "roomNo": room_key, "tower": 1, "landlord": "康",
            "layout": layout, "price": price, "password": "", "remark": "",
            "status": status, "media": []}


class NativeStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "house_v2.db"
        self.media = Path(self.tmp.name) / "media"
        self.store = hs_mod.HouseStore(self.db, media_root=self.media)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_media_save_read_delete(self):
        rel = self.store.media.save_house_media("1-2059", "1-2059-JPG-abcd-1.jpg", b"img")
        self.assertTrue(rel.startswith("houses/1-2059/"))
        self.assertEqual(self.store.media.read_house_media("1-2059", "1-2059-JPG-abcd-1.jpg"), b"img")
        self.store.media.delete_house_media("1-2059", "1-2059-JPG-abcd-1.jpg")
        self.assertIsNone(self.store.media.read_house_media("1-2059", "1-2059-JPG-abcd-1.jpg"))

    def test_media_reject_traversal_and_bad_ext(self):
        # 穿越片段被清洗为安全目录段，不会落到 root 之外
        rel = self.store.media.save_house_media("../etc", "x.jpg", b"x")
        self.assertNotIn("..", rel)
        with self.assertRaises(ValueError):
            self.store.media.save_house_media("1-2059", "evil.exe", b"x")

    def test_batch_delete_media_one_event_one_push_one_op(self):
        room = "1-2131下"
        names = ["a.jpg", "b.jpg", "c.mp4"]
        for name in names:
            self.store.media.save_house_media(room, name, b"x")
        self.store.upsert_house({
            "roomKey": room, "roomNo": "2131下", "tower": 1, "landlord": "业主",
            "layout": "单间下层", "price": 800, "password": "", "remark": "",
            "status": "available",
            "media": [{"objectKey": f"houses/{room}/{n}", "fileName": n,
                       "kind": "video" if n.endswith(".mp4") else "image"}
                      for n in names],
        }, operator="康(iPhone)")
        before = self.store.get_house(room)
        outbox_before = len(self.store.pending_outbox(100))
        result = self.store.delete_media_refs_and_files(
            room, ["a.jpg", "c.mp4"], operator="康(iPhone)")
        self.assertEqual(result["removed"], 2)
        self.assertEqual(result["action"], "删除媒体")
        self.assertIn("删除图片 1 个", result["summary"])
        self.assertIn("视频 1 个", result["summary"])
        after = self.store.get_house(room)
        self.assertEqual(after["revision"], before["revision"] + 1)
        self.assertEqual([m["fileName"] for m in after["media"]], ["b.jpg"])
        ledger = self.store.ledger(room)
        self.assertEqual(sum(1 for e in ledger if e["action"] == "删除媒体"), 1)
        self.assertEqual(ledger[0]["detail"], "删除图片 1 个、视频 1 个")
        self.assertEqual(len(self.store.pending_outbox(100)), outbox_before + 1)
        ops = self.store.list_ops(10)
        self.assertEqual(sum(1 for o in ops if o["op"] == "房源·删除媒体·成功"), 1)
        # 幂等：同一批再删一次，不新增账本/推送/日志
        again = self.store.delete_media_refs_and_files(
            room, ["a.jpg", "c.mp4"], operator="康(iPhone)")
        self.assertEqual(again["removed"], 0)
        self.assertEqual(len(self.store.ledger(room)), len(ledger))
        self.assertEqual(len(self.store.pending_outbox(100)), outbox_before + 1)
        self.assertEqual(len(self.store.list_ops(10)), len(ops))

    def test_legacy_single_delete_coalesced_one_event_one_push_one_op(self):
        room = "1-943A上"
        names = ["a.jpg", "b.jpg", "c.mp4"]
        for name in names:
            self.store.media.save_house_media(room, name, b"x")
        self.store.upsert_house({
            "roomKey": room, "roomNo": "943A上", "tower": 1, "landlord": "康",
            "layout": "单间", "price": 1000, "password": "", "remark": "",
            "status": "available",
            "media": [{"objectKey": f"houses/{room}/{n}", "fileName": n,
                       "kind": "video" if n.endswith(".mp4") else "image"}
                      for n in names],
        }, operator="康(iPhone)")
        outbox_before = len(self.store.pending_outbox(100))
        for name in names:
            self.assertTrue(self.store.delete_media_ref_and_file(
                room, name, operator="康(iPhone)"))
        ledger = self.store.ledger(room)
        deletes = [e for e in ledger if e["action"].startswith("删除")]
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0]["action"], "删除媒体")
        self.assertEqual(deletes[0]["detail"], "删除图片 2 个；删除视频 1 个")
        self.assertEqual(len(self.store.pending_outbox(100)), outbox_before + 1)
        ops = [o for o in self.store.list_ops(20) if o["room"] == room]
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["op"], "房源·删除媒体·成功")
        self.assertEqual(ops[0]["detail"], "删除图片 2 个；删除视频 1 个")

    def test_explicit_action_id_never_merges_a_different_action(self):
        room = "1-900AB上"
        names = ["a.jpg", "b.jpg", "c.jpg"]
        for name in names:
            self.store.media.save_house_media(room, name, b"x")
        self.store.upsert_house({
            "roomKey": room, "roomNo": "900AB上", "tower": 1, "landlord": "康",
            "layout": "单间", "price": 1000, "password": "", "remark": "",
            "status": "available",
            "media": [{"objectKey": f"houses/{room}/{n}", "fileName": n, "kind": "image"}
                      for n in names],
        }, operator="康(iPhone)")
        # 同一 actionId 的两个文件并成一条；紧接着另一个 actionId 必须独立，
        # 不能被 2 秒时间窗口误并进上一动作。
        for name, aid in (("a.jpg", "act-one"), ("b.jpg", "act-one"), ("c.jpg", "act-two")):
            self.assertTrue(self.store.delete_media_ref_and_file(
                room, name, operator="康(iPhone)", action_id=aid))
        deletes = [e for e in self.store.ledger(room) if e["action"].startswith("删除")]
        self.assertEqual(len(deletes), 2)
        details = sorted(e["detail"] for e in deletes)
        self.assertEqual(details, ["删除图片 1 个", "删除图片 2 个"])
        ops = [o for o in self.store.list_ops(20) if o["room"] == room]
        self.assertEqual(len(ops), 2)

    def test_profile_roundtrip(self):
        prof = self.store.profile_set(name="梁涛", phone="13288251132", qr_path="profile/qrcode.jpg")
        self.assertEqual(prof["name"], "梁涛")
        self.assertEqual(prof["phone"], "13288251132")
        again = self.store.profile_get()
        self.assertEqual(again["name"], "梁涛")

    def test_config_roundtrip(self):
        self.store.config_set("app", {"compressUpload": True, "version": "1.0"})
        cfg = self.store.config_get("app")
        self.assertEqual(cfg["compressUpload"], True)
        self.assertEqual(cfg["version"], "1.0")

    def test_share_records(self):
        self.store.share_records_add("1-2059", "wechat", "脱敏卡片", "涛", owner="acctA")
        recs = self.store.share_records_list(owner="acctA")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["roomKey"], "1-2059")
        self.assertEqual(recs[0]["owner"], "acctA")

    def test_profile_and_share_stats_isolated_by_owner(self):
        self.store.profile_set(name="A", phone="111", owner="acctA")
        self.store.profile_set(name="B", phone="222", owner="acctB")
        self.assertEqual(self.store.profile_get("acctA")["name"], "A")
        self.assertEqual(self.store.profile_get("acctB")["name"], "B")
        # 第二个账号看不到第一个账号的名片
        self.assertEqual(self.store.profile_get("acctC")["name"], "")

        a = self.store.share_records_add("1-101", "wechat", "A分享", "A", owner="acctA")
        b = self.store.share_records_add("1-201", "wechat", "B分享", "B", owner="acctB")
        self.store.share_visit_add(int(a["id"]), "1-101", "masked", "wechat", "v1", "h", "ua")
        self.store.share_visit_add(int(a["id"]), "1-101", "masked", "wechat", "v1", "h", "ua")
        self.store.share_visit_add(int(b["id"]), "1-201", "masked", "wechat", "v2", "h", "ua")
        self.assertEqual(len(self.store.share_records_list(owner="acctA")), 1)
        self.assertEqual(len(self.store.share_records_list(owner="acctB")), 1)
        self.assertEqual(self.store.share_stats(7, "acctA")["visits"], 2)
        self.assertEqual(self.store.share_stats(7, "acctA")["shares"], 1)
        self.assertEqual(self.store.share_stats(7, "acctB")["visits"], 1)
        self.assertEqual(self.store.share_stats(7, "acctB")["shares"], 1)
        # 旧的无归属记录只被首个登录账号认领一次，不能继续被别的账号读到
        legacy = self.store.share_records_add("1-301", "wechat", "老记录", "老")
        self.assertEqual(len(self.store.share_records_list(owner="acctD")), 1)
        self.assertEqual(len(self.store.share_records_list(owner="acctE")), 0)

    def test_public_rooms_only_available(self):
        self.store.upsert_house(make_house("1-101", status="available"), operator="t")
        self.store.upsert_house(make_house("1-102", status="rented"), operator="t")
        rooms = self.store.public_rooms()
        keys = [r["roomKey"] for r in rooms]
        self.assertIn("1-101", keys)
        self.assertNotIn("1-102", keys)

    def test_public_single_only_available(self):
        self.store.upsert_house(make_house("1-201", status="available"), operator="t")
        self.store.upsert_house(make_house("1-202", status="rented"), operator="t")
        one = self.store.public_single("1-201")
        self.assertIsNotNone(one)
        self.assertEqual(one["roomKey"], "1-201")
        self.assertNotIn("landlord", one)  # 脱敏不返回房东
        self.assertIsNone(self.store.public_single("1-202"))
        self.assertIsNone(self.store.public_single("1-404"))

    def _render_single(self, mode):
        import h5_page
        self.store.upsert_house(make_house("1-2059", price=1100), operator="t")
        self.store.media.save_share_asset("1-2059", "cover.jpg", b"cover")
        self.store.media.save_house_media("1-2059", "1-2059-a.jpg", b"img")
        self.store.upsert_house({"roomKey":"1-2059","roomNo":"1-2059","tower":1,
                                 "landlord":"康","layout":"单间","price":1100,
                                 "password":"1234","remark":"全屋定制",
                                 "status":"available",
                                 "media":[{"fileName":"1-2059-a.jpg","kind":"image"}]}, operator="t")
        class H:
            headers = {"Host": "114.132.93.85:8082", "X-Forwarded-Proto": "http"}
        return h5_page.render_single(self.store, H(), "tok", "1-2059", mode)

    def test_h5_masked_hides_internal(self):
        html = self._render_single("masked")
        self.assertIn("米兰公馆", html)
        self.assertIn("单间", html)
        self.assertNotIn("1100", html)
        self.assertNotIn("1234", html)
        self.assertNotIn("全屋定制", html)
        # 脱敏页源码/localStorage/媒体 URL 都不能出现房号
        self.assertNotIn("1-2059", html)
        self.assertIn("/api/public/media/share/~", html)
        self.assertNotIn("__GALLERY__", html)

    def test_h5_full_shows_details(self):
        html = self._render_single("full")
        self.assertIn("1-2059", html)
        self.assertIn("1100", html)
        self.assertIn("1234", html)

    def test_h5_og_and_token_media(self):
        html = self._render_single("masked")
        self.assertIn('property="og:title"', html)
        self.assertIn('property="og:image"', html)
        self.assertIn("/api/public/media/share/~", html)
        full = self._render_single("full")
        self.assertIn("/api/public/media/share/1-2059/cover.jpg?t=tok", full)

    def test_h5_collection_and_list(self):
        import h5_page
        for key, price, layout in (("1-101", 900, "单间"), ("1-102", 1300, "一房一厅")):
            self.store.upsert_house(make_house(key, price=price, layout=layout), operator="t")
        class H:
            headers = {"Host": "114.132.93.85:8082", "X-Forwarded-Proto": "http"}
        col = h5_page.render_collection(self.store, H(), "tok", ["1-101", "1-102"], "masked")
        self.assertIn("单间", col)
        self.assertIn("一房一厅", col)
        self.assertNotIn("900", col)
        rooms = h5_page.render_list(self.store, H(), "tok")
        self.assertIn("米兰公馆 · 在租房源", rooms)
        self.assertIn("单间", rooms)
        self.assertNotIn("康", rooms)

    def test_share_asset_alias_hides_room(self):
        asset = self.store.register_share_asset(7, "houses/1-2059/1-2059-JPG-abc.jpg")
        self.assertTrue(asset)
        self.assertNotIn("1-2059", asset)
        self.assertEqual(
            self.store.resolve_share_asset(7, asset),
            "houses/1-2059/1-2059-JPG-abc.jpg")
        self.assertEqual(self.store.resolve_share_asset(8, asset), "")

    def test_share_token_roundtrip(self):
        from share_auth import ShareSigner
        signer = ShareSigner(Path(self.tmp.name) / "secret")
        exp = signer.expires(2)
        token = signer.sign(1, exp)
        self.assertEqual(signer.verify(token)["sid"], 1)
        self.assertEqual(signer.verify(token + "x"), None)
        expired = signer.sign(1, int(__import__("time").time()) - 1)
        self.assertEqual(signer.verify(expired), None)

    def test_media_stream_same_name_does_not_overwrite(self):
        import io
        rel1 = self.store.media.save_house_media_stream(
            "1-2222", "1-2222", io.BytesIO(b"first"), 5, allow_unknown_ext=True)
        rel2 = self.store.media.save_house_media_stream(
            "1-2222", "1-2222", io.BytesIO(b"second"), 6, allow_unknown_ext=True)
        self.assertNotEqual(rel1, rel2)
        self.assertEqual(self.store.media.read_house_media("1-2222", "1-2222.jpg"), b"first")
        second_name = rel2.rsplit("/", 1)[-1]
        self.assertEqual(self.store.media.read_house_media("1-2222", second_name), b"second")

    def test_ops_append_list_delete(self):
        self.store.append_op("房源", "修改租金", "成功", "租金 600→700", "1-2222", "涛")
        recs = self.store.list_ops()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["op"], "房源·修改租金·成功")
        self.assertEqual(recs[0]["room"], "1-2222")
        self.assertTrue(self.store.delete_op(op_id=recs[0]["id"]))
        self.assertEqual(self.store.list_ops(), [])

    def test_hard_delete_removes_disk_media(self):
        self.store.media.save_house_media("1-2059", "1-2059-JPG-abcd-1.jpg", b"img")
        self.store.upsert_house(make_house("1-2059"), operator="t")
        self.store.hard_delete("1-2059", operator="t")
        self.assertIsNone(self.store.media.read_house_media("1-2059", "1-2059-JPG-abcd-1.jpg"))
        self.assertIsNone(self.store.get_house("1-2059"))


if __name__ == "__main__":
    unittest.main()
