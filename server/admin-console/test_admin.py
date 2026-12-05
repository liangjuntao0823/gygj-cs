#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""管理后台（admin-console）单测：鉴权会话、电表聚合/控制、房源管理、通知范围、路由。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "house-keeper"))
sys.path.insert(0, str(HERE.parent / "meter-watch"))
sys.path.insert(0, str(HERE.parent / "notify-hub"))

import admin_auth as aauth          # noqa: E402
import admin_sys as asym            # noqa: E402
import admin_meter as amet          # noqa: E402
import admin_house as ahou          # noqa: E402
import admin_push as apush        # noqa: E402
import admin_web as aw              # noqa: E402
import house_store as hs            # noqa: E402


# ---------------------------------------------------------------------------
# 假数据源
# ---------------------------------------------------------------------------

class FakeMeterStore:
    def __init__(self, tenants: dict[str, Any], state: dict[str, Any], svc: dict[str, Any]):
        self._tenants = tenants
        self._state = state
        self.svc = svc

    def load_tenants(self) -> dict[str, Any]:
        return self._tenants

    def save_tenants(self, tenants: dict[str, Any]) -> None:
        self._tenants = tenants

    def load_state_doc(self) -> dict[str, Any]:
        return self._state

    def save_state_doc(self, doc: dict[str, Any]) -> None:
        self._state = doc

    def save_service(self, svc: dict[str, Any]) -> None:
        self.svc = svc

    def upsert_config(self, token: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        t = self._tenants.get(token)
        if t is None:
            return None
        if "enabled" in payload:
            t["enabled"] = bool(payload["enabled"])
        s = payload.get("settings")
        if isinstance(s, dict):
            cur = t.setdefault("settings", {})
            cur.update({k: v for k, v in s.items() if v is not None})
        if "meters" in payload:
            t["meters"] = payload["meters"]
        if "notify_user_token" in payload:
            t["notify_user_token"] = payload["notify_user_token"]
        return t


class FakeHubStore:
    def __init__(self, users: dict[str, Any]):
        self._users = users
        self.lock = None

    def doc(self) -> dict[str, Any]:
        return {"users": self._users}

    def get_user(self, token: str) -> dict[str, Any] | None:
        return self._users.get(token)


class FakeHub:
    def __init__(self, users: dict[str, Any]):
        self.users = users
        self.store = FakeHubStore(users)
        self.dispatch_calls: list[dict[str, Any]] = []
        self.broadcast_calls: list[dict[str, Any]] = []
        self.test_calls: list[dict[str, Any]] = []

    def admin_tokens(self):
        return [t for t, u in self.users.items()
                if isinstance(u, dict) and u.get("role") == "admin"]

    def send_test(self, token, channels=None):
        self.test_calls.append({"token": token, "channels": channels})
        return {"ok": True, "sent": 1, "total": 1}

    def test_wechat(self, token):
        self.test_calls.append({"token": token, "channels": ["wechat"]})
        return {"ok": True, "sent": 1, "total": 1}

    def test_wecom(self, token):
        self.test_calls.append({"token": token, "channels": ["wecom"]})
        return {"ok": True, "sent": 1, "total": 1}

    def test_template(self, token, module, event, channel):
        self.test_calls.append({"token": token, "module": module,
                                "event": event, "channel": channel})
        return {"ok": True, "sent": 1, "total": 1}

    def dispatch(self, user_token, module, event_type, title, body, data=None, **kw):
        self.dispatch_calls.append({"user": user_token, "module": module,
                                    "title": title, "body": body, "data": data})
        return {"ok": True, "sent": 1, "total": 1}

    def broadcast(self, module, event_type, title, body, **kw):
        self.broadcast_calls.append({"module": module, "title": title, "body": body})
        return {"ok": True, "sent": 2, "total": 2, "users": 1}

    def clear_bark_devices(self, token):
        user = self.users.get(str(token or ""))
        if not isinstance(user, dict):
            return None
        user["devices"] = []
        return {"username": user.get("username", ""), "devices": []}


# ---------------------------------------------------------------------------
# 鉴权
# ---------------------------------------------------------------------------

class AuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.auth = aauth.AdminAuth(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_initial_admin_must_change(self) -> None:
        res = self.auth.login("admin", "admin")
        self.assertTrue(res["ok"])
        self.assertTrue(res["mustChange"])
        self.assertEqual(res["username"], "admin")

    def test_wrong_password_rejected(self) -> None:
        self.assertFalse(self.auth.login("admin", "nope")["ok"])

    def test_change_password_clears_flag_and_old_fails(self) -> None:
        login = self.auth.login("admin", "admin")
        token = login["token"]
        res = self.auth.change_password(token, "newpass123")
        self.assertTrue(res["ok"])
        self.assertFalse(self.auth.must_change("admin"))
        self.assertFalse(self.auth.login("admin", "admin")["ok"])
        self.assertTrue(self.auth.login("admin", "newpass123")["ok"])

    def test_empty_password_rejected(self) -> None:
        token = self.auth.login("admin", "admin")["token"]
        res = self.auth.change_password(token, "   ")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "password_required")

    def test_session_verify_and_logout(self) -> None:
        token = self.auth.login("admin", "admin")["token"]
        self.assertEqual(self.auth.verify(token), "admin")
        self.auth.logout(token)
        self.assertIsNone(self.auth.verify(token))


# ---------------------------------------------------------------------------
# 电表值守后台
# ---------------------------------------------------------------------------

class MeterConsoleTests(unittest.TestCase):
    def _build(self) -> tuple[FakeMeterStore, FakeHub, amet.MeterConsole]:
        tenants = {
            "tok_aaaa1111": {
                "enabled": True, "device": "iPhone-甲",
                "created_at": "2026-11-25T01:00:00", "updated_at": "2026-11-25T02:00:00",
                "settings": {"openId": "oid-1", "lowThreshold": 30.0,
                             "lowAlertEnabled": True, "pollIntervalSeconds": 3600},
                "meters": [{"uid": "m1", "room": "2-1006"}, {"uid": "m2", "room": "1-1761"}],
                "bark_keys": ["k1"], "notify_user_token": "hub-u1",
            },
            "tok_bbbb2222": {
                "enabled": False, "device": "iPhone-乙",
                "created_at": "2026-11-25T01:10:00", "updated_at": "2026-11-25T01:10:00",
                "settings": {"openId": "oid-2", "lowThreshold": 25.0,
                             "lowAlertEnabled": False, "pollIntervalSeconds": 1800},
                "meters": [{"uid": "m3", "room": "1-2219"}],
                "bark_keys": [], "notify_user_token": "hub-u2",
            },
        }
        state = {"tenants": {
            "tok_aaaa1111": {"last_round_at": 1000.0, "last_ok_at": 1000.0,
                             "consecutive_failures": 0, "last_error": "",
                             "meters": {"m1": {"shengyu": 15.8, "leiji": 100, "zhuangtai": "正常", "shijian": "02:40"}}},
            "tok_bbbb2222": {"meters": {}},
        }}
        svc = {"enroll_code": "code-init", "enroll_code_rotated_at": 0.0}
        store = FakeMeterStore(tenants, state, svc)
        hub = FakeHub({"hub-u1": {"username": "涛", "devices": [{"bark_key": "k1"}],
                                  "prefs": {"enabled": True, "modules": {"meter": True}}},
                        "hub-u2": {"username": "乙", "devices": [],
                                   "prefs": {"enabled": True, "modules": {"meter": False}}}})
        return store, hub, amet.MeterConsole(store, hub)

    def test_summary_counts(self) -> None:
        _, _, mc = self._build()
        d = mc.tenants()
        s = d["summary"]
        self.assertEqual(s["tenants"], 2)
        self.assertEqual(s["active"], 1)
        self.assertEqual(s["paused"], 1)
        self.assertEqual(s["meters"], 3)
        self.assertEqual(s["pushOk"], 1)
        self.assertEqual(s["pushBad"], 1)

    def test_detail_fields_and_low_flag(self) -> None:
        store, _, mc = self._build()
        doc = store.load_state_doc()
        doc["tenants"]["tok_aaaa1111"]["meters"]["m1"]["history"] = [
            {"t": 1699999000.0, "s": 18.0, "l": 90.0},
            {"t": 1700000000.0, "s": 15.8, "l": 100.0},
        ]
        store.save_state_doc(doc)
        t0 = mc.tenants()["tenants"][0]
        self.assertEqual(t0["settings"]["lowThreshold"], 30.0)
        self.assertEqual(t0["settings"]["pollIntervalSeconds"], 3600)
        self.assertEqual(t0["hub"]["username"], "涛")
        self.assertTrue(t0["meters"][0]["low"])  # 15.8 <= 30
        hist = mc.meter_history("tok_aaaa1111", "m1")
        self.assertTrue(hist["ok"])
        self.assertEqual(hist["count"], 2)
        self.assertEqual(hist["history"][-1]["s"], 15.8)
        self.assertEqual(mc.meter_history("tok_aaaa1111", "m404")["history"], [])

    def test_delete_tenant_removes_tenant_and_state_only(self) -> None:
        store, _, mc = self._build()
        res = mc.delete_tenant("tok_bbbb2222")
        self.assertTrue(res["ok"])
        self.assertNotIn("tok_bbbb2222", store.load_tenants())
        self.assertNotIn("tok_bbbb2222", store.load_state_doc()["tenants"])
        self.assertIn("tok_aaaa1111", store.load_tenants())
        self.assertIn("tok_aaaa1111", store.load_state_doc()["tenants"])
        self.assertFalse(mc.delete_tenant("tok_bbbb2222")["ok"])

    def test_delete_tenant_by_masked_token(self) -> None:
        store, _, mc = self._build()
        masked = mc.tenants()["tenants"][1]["token"]
        self.assertTrue(mc.delete_tenant(masked)["ok"])
        self.assertNotIn("tok_bbbb2222", store.load_tenants())

    def test_set_enabled(self) -> None:
        store, _, mc = self._build()
        res = mc.set_enabled("tok_bbbb2222", True)
        self.assertTrue(res["ok"])
        self.assertTrue(store.load_tenants()["tok_bbbb2222"]["enabled"])

    def test_update_settings(self) -> None:
        store, _, mc = self._build()
        res = mc.update_settings("tok_aaaa1111", {"lowThreshold": 20.0, "pollIntervalSeconds": 7200})
        self.assertTrue(res["ok"])
        self.assertEqual(store.load_tenants()["tok_aaaa1111"]["settings"]["lowThreshold"], 20.0)

    def test_resolve_token_masked(self) -> None:
        _, _, mc = self._build()
        masked = mc.tenants()["tenants"][0]["token"]
        self.assertEqual(mc.resolve_token(masked), "tok_aaaa1111")

    def test_code_rotate_and_expiry(self) -> None:
        store, _, mc = self._build()
        info = mc.code_info()
        self.assertEqual(info["enrollCode"], "code-init")
        # 把轮换时间置为 25 小时前 -> 惰性自动换新
        store.svc["enroll_code_rotated_at"] = __import__("time").time() - 25 * 3600
        info2 = mc.code_info()
        self.assertNotEqual(info2["enrollCode"], "code-init")
        self.assertGreater(info2["remainingSec"], 0)
        self.assertRegex(info2["enrollCode"], r"^\d{8}$")
        # 手动轮换再次换新
        before = info2["enrollCode"]
        res = mc.rotate_code()
        self.assertTrue(res["ok"])
        self.assertNotEqual(res["enrollCode"], before)
        self.assertRegex(res["enrollCode"], r"^\d{8}$")

    def test_snapshot_export(self) -> None:
        _, _, mc = self._build()
        data, fname = mc.snapshot_export()
        self.assertTrue(fname.startswith("meter-snapshot-"))
        doc = json.loads(data.decode("utf-8"))
        self.assertEqual(doc["summary"]["tenants"], 2)


# ---------------------------------------------------------------------------
# 房源后台
# ---------------------------------------------------------------------------

class HouseConsoleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = hs.HouseStore(Path(self.tmp.name) / "house.db")
        self.console = ahou.HouseConsole(self.store)
        self.store.upsert_house({"roomKey": "1-2059", "roomNo": "2059", "tower": 1,
                                  "landlord": "康", "layout": "单间", "price": 1000,
                                  "status": "available"}, operator="t")
        self.store.upsert_house({"roomKey": "2-1006", "roomNo": "1006", "tower": 2,
                                  "landlord": "业主", "layout": "复式", "price": 1300,
                                  "status": "rented"}, operator="t")

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_list_filters(self) -> None:
        all_h = self.console.list()["houses"]
        self.assertEqual(len(all_h), 2)
        self.assertEqual(len(self.console.list(tower="1")["houses"]), 1)
        self.assertEqual(len(self.console.list(status="rented")["houses"]), 1)
        self.assertEqual(len(self.console.list(q="2059")["houses"]), 1)

    def test_list_pagination(self) -> None:
        page = self.console.list(page=1, page_size=1)
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["returned"], 1)
        self.assertEqual(page["totalPages"], 2)
        self.assertEqual(len(page["houses"]), 1)

    def test_create_new_and_reject_duplicate(self) -> None:
        res = self.console.create("1-1888", {"landlord": "康", "layout": "单间",
                                              "price": 900, "status": "available"})
        self.assertTrue(res["ok"])
        self.assertIsNotNone(self.console.detail("1-1888"))
        dup = self.console.create("1-1888", {"landlord": "康"})
        self.assertFalse(dup["ok"])
        self.assertEqual(dup["error"], "exists")

    def test_detail_has_ledger(self) -> None:
        doc = self.console.detail("1-2059")
        self.assertIsNotNone(doc)
        self.assertTrue(len(doc["ledger"]) >= 1)

    def test_update_fields(self) -> None:
        res = self.console.update("1-2059", {"price": 1100, "landlord": "康师傅"})
        self.assertTrue(res["ok"])
        doc = self.console.detail("1-2059")
        self.assertEqual(doc["price"], 1100)
        self.assertEqual(doc["landlord"], "康师傅")

    def test_not_found_update(self) -> None:
        res = self.console.update("9-9999", {"price": 1})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "not_found")

    def test_update_writes_notify_scope_to_outbox(self) -> None:
        res = self.console.update("1-2059", {"price": 1100},
                                  notify_scope="self", notify_user_token="nt_x")
        self.assertTrue(res["ok"])
        last = self.store.pending_outbox()[-1]
        self.assertEqual(last["data"]["notifyScope"], "self")
        self.assertEqual(last["data"]["notifyUserToken"], "nt_x")

    def test_delete_is_permanent_and_queues_scope(self) -> None:
        before = len(self.store.pending_outbox(500))
        res = self.console.delete("2-1006", notify_scope="none")
        self.assertTrue(res["ok"])
        self.assertEqual(res["hardDelete"], True)
        self.assertIsNone(self.console.detail("2-1006"))
        self.assertEqual([h["roomKey"] for h in self.console.list()["houses"]], ["1-2059"])
        # b82 口径：notifyScope=none 只同步、不推送，连 outbox 行都不写。
        self.assertEqual(len(self.store.pending_outbox(500)), before)

    def test_export_json_and_csv(self) -> None:
        jdata, jname = self.console.export_json()
        self.assertTrue(jname.endswith(".json"))
        self.assertIn(b"2059", jdata)
        cdata, cname = self.console.export_csv()
        self.assertTrue(cname.endswith(".csv"))
        self.assertIn("2059", cdata.decode("utf-8-sig"))


# ---------------------------------------------------------------------------
# 通知范围
# ---------------------------------------------------------------------------

class NotifyScopeTests(unittest.TestCase):
    def _admin(self, hub: FakeHub) -> Any:
        return type("A", (), {"hub": hub, "meter": None, "house": None, "auth": None,
                              "sys": None})()

    def test_none_does_not_call(self) -> None:
        hub = FakeHub({})
        res = aw._notify(self._admin(hub), "none", "house", "t", "b")
        self.assertEqual(res["reason"], "not_requested")
        self.assertEqual(hub.dispatch_calls, [])
        self.assertEqual(hub.broadcast_calls, [])

    def test_self_dispatches_to_user(self) -> None:
        hub = FakeHub({"hub-u1": {"username": "涛", "devices": []}})
        res = aw._notify(self._admin(hub), "self", "meter", "t", "b", "hub-u1")
        self.assertEqual(res["reason"], "dispatched")
        self.assertEqual(len(hub.dispatch_calls), 1)
        self.assertEqual(hub.dispatch_calls[0]["user"], "hub-u1")
        self.assertEqual(hub.broadcast_calls, [])

    def test_all_broadcasts(self) -> None:
        hub = FakeHub({})
        res = aw._notify(self._admin(hub), "all", "house", "t", "b")
        self.assertEqual(res["reason"], "broadcast")
        self.assertEqual(len(hub.broadcast_calls), 1)


# ---------------------------------------------------------------------------
# 路由（轻量 fake handler）
# ---------------------------------------------------------------------------

class FakeHandler:
    def __init__(self, path: str, body: dict[str, Any] | None = None, cookie: str = "",
                 headers: dict[str, str] | None = None):
        import io
        self.path = path
        self._body = body
        raw = json.dumps(body or {}).encode("utf-8")
        self.headers = {"Cookie": cookie, "Content-Type": "application/json",
                        "Content-Length": str(len(raw))}
        if headers:
            self.headers.update(headers)
        self.status = 0
        self.sent: dict[str, Any] = {}
        self.cookies: dict[str, str] = {}
        self._raw = raw
        self._buf = io.BytesIO()

    def send_response(self, code: int) -> None:
        self.status = code

    def send_header(self, k: str, v: str) -> None:
        if k == "Set-Cookie":
            kk, vv = v.split("=", 1)
            self.cookies[kk] = vv.split(";")[0]
        self.sent[k] = v

    def end_headers(self) -> None:
        pass

    @property
    def rfile(self) -> Any:
        import io
        return io.BytesIO(self._raw)

    @property
    def wfile(self) -> Any:
        return self._buf

    def json_body(self) -> dict[str, Any]:
        return json.loads(self._buf.getvalue().decode("utf-8"))


class SystemBoardTests(unittest.TestCase):
    def test_mahjong_service_is_visible_and_controllable(self) -> None:
        meta = asym.SERVICES["jianli-majiang.service"]
        self.assertEqual(meta["display"], "jianli-majiang（麻将服务 · 8878）")
        self.assertTrue(meta["can_control"])
        self.assertIn("麻将", meta["desc"])

    def test_monthly_traffic_accumulates_persists_and_rolls_over(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / asym.TRAFFIC_FILE
            board = asym.SystemBoard(traffic_path=path, monthly_quota_bytes=10_000_000)
            first = board.update_traffic(1_000_000, 2_000_000, "2026-12", seed_current=True)
            self.assertEqual(first["usedOutBytes"], 2_000_000)
            self.assertEqual(first["remainingBytes"], 8_000_000)
            second = board.update_traffic(1_500_000, 2_500_000, "2026-12")
            self.assertEqual(second["usedOutBytes"], 2_500_000)
            self.assertEqual(second["remainingBytes"], 7_500_000)
            again = asym.SystemBoard(traffic_path=path, monthly_quota_bytes=10_000_000)
            third = again.update_traffic(2_000_000, 3_000_000, "2026-12")
            self.assertEqual(third["usedOutBytes"], 3_000_000)
            rolled = again.update_traffic(100_000, 100_000, "2027-01", seed_current=False)
            self.assertEqual(rolled["usedOutBytes"], 0)
            self.assertEqual(rolled["remainingBytes"], 10_000_000)
            # 重启后计数器变小：当前值即本次开机后的用量，不能算成负数。
            after_reboot = again.update_traffic(50_000, 80_000, "2027-01")
            self.assertEqual(after_reboot["usedOutBytes"], 80_000)


class AdminAuditTests(unittest.TestCase):
    def test_audit_survives_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "admin_audit.json"
            board = asym.SystemBoard(path)
            board.record("涛", "login", "后台", "登录成功")
            board.record("涛", "update", "房源 1-2334", "PUT /admin/api/house/houses/1-2334")
            again = asym.SystemBoard(path)
            rows = again.audit_log()
            self.assertEqual([x["action"] for x in rows], ["update", "login"])
            self.assertEqual(rows[0]["actor"], "涛")
            self.assertEqual(rows[0]["target"], "房源 1-2334")

    def test_login_and_house_write_are_logged(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        auth = aauth.AdminAuth(tmp.name)
        store = hs.HouseStore(Path(tmp.name) / "house.db")
        self.addCleanup(store.close)
        store.upsert_house({"roomKey": "1-2334", "roomNo": "2334", "tower": 1,
                            "landlord": "康", "layout": "单间", "price": 1100,
                            "status": "available"}, operator="t")
        admin = type("A", (), {"auth": auth, "sys": asym.SystemBoard(),
                               "meter": None, "house": ahou.HouseConsole(store),
                               "hub": FakeHub({})})()
        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", admin)
        cookie = f"admin_session={login.cookies['admin_session']}"
        h = FakeHandler("/admin/api/house/houses/1-2334",
                        {"fields": {"price": 1200}, "notifyScope": "none"}, cookie=cookie)
        aw.route_request(h, "PUT", "/admin/api/house/houses/1-2334", admin)
        rows = admin.sys.audit_log()
        self.assertEqual(rows[0]["action"], "update")
        self.assertEqual(rows[0]["target"], "房源 1-2334")
        self.assertTrue(any(x["action"] == "login" for x in rows))
        self.assertFalse(any("1200" in x["detail"] for x in rows))

    def test_write_request_classifies_push_and_backup(self) -> None:
        admin = type("A", (), {"sys": asym.SystemBoard()})()
        aw._audit_write_request(admin, "涛", "POST", "/admin/api/push/users/tk/prefs")
        aw._audit_write_request(admin, "涛", "POST", "/admin/api/backup/create")
        rows = admin.sys.audit_log()
        self.assertEqual(rows[0]["action"], "backup")
        self.assertEqual(rows[1]["target"], "用户推送设置")


class RouteTests(unittest.TestCase):
    def _admin(self) -> Any:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        auth = aauth.AdminAuth(tmp.name)
        store = hs.HouseStore(Path(tmp.name) / "house.db")
        meter = amet.MeterConsole(FakeMeterStore({}, {"tenants": {}}, {"enroll_code": "x"}),
                                   FakeHub({}))
        house = ahou.HouseConsole(store)
        return type("A", (), {"auth": auth, "sys": asym.SystemBoard(),
                              "meter": meter, "house": house, "hub": FakeHub({})})()

    def test_static_page(self) -> None:
        h = FakeHandler("/admin/")
        self.assertTrue(aw.route_request(h, "GET", "/admin/", self._admin()))
        self.assertEqual(h.status, 200)

    def test_meta_public_when_unauthenticated(self) -> None:
        h = FakeHandler("/admin/api/meta")
        done = aw.route_request(h, "GET", "/admin/api/meta", self._admin())
        self.assertTrue(done)
        self.assertEqual(h.status, 200)
        doc = h.json_body()
        self.assertFalse(doc["authenticated"])
        self.assertIsNone(doc["username"])
        self.assertFalse(doc["mustChange"])

    def test_login_then_meta(self) -> None:
        admin = self._admin()
        h = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(h, "POST", "/admin/api/login", admin)
        self.assertEqual(h.status, 200)
        cookie = f"admin_session={h.cookies['admin_session']}"
        h2 = FakeHandler("/admin/api/meta", cookie=cookie)
        aw.route_request(h2, "GET", "/admin/api/meta", admin)
        self.assertEqual(h2.status, 200)
        doc = h2.json_body()
        self.assertTrue(doc["authenticated"])
        self.assertEqual(doc["username"], "admin")
        self.assertTrue(doc["mustChange"])

    def test_house_update_queues_outbox_without_direct_broadcast(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        auth = aauth.AdminAuth(tmp.name)
        store = hs.HouseStore(Path(tmp.name) / "house.db")
        self.addCleanup(store.close)
        store.upsert_house({"roomKey": "1-2059", "roomNo": "2059", "tower": 1,
                            "landlord": "康", "layout": "单间", "price": 1000,
                            "status": "available"}, operator="t")
        hub = FakeHub({})
        admin = type("A", (), {"auth": auth, "sys": None, "meter": None,
                               "house": ahou.HouseConsole(store), "hub": hub})()
        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", admin)
        cookie = f"admin_session={login.cookies['admin_session']}"
        h = FakeHandler("/admin/api/house/houses/1-2059",
                        {"fields": {"price": 1100}, "notifyScope": "all"}, cookie=cookie)
        self.assertTrue(aw.route_request(h, "PUT", "/admin/api/house/houses/1-2059", admin))
        self.assertEqual(h.status, 200)
        self.assertEqual(hub.broadcast_calls, [])       # 后台不再直接广播
        last = store.pending_outbox()[-1]
        self.assertEqual(last["data"]["notifyScope"], "all")  # 只留一条待发事件

    def test_house_create_route_creates_and_rejects_duplicate(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        auth = aauth.AdminAuth(tmp.name)
        store = hs.HouseStore(Path(tmp.name) / "house.db")
        self.addCleanup(store.close)
        hub = FakeHub({})
        admin = type("A", (), {"auth": auth, "sys": None, "meter": None,
                               "house": ahou.HouseConsole(store), "hub": hub})()
        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", admin)
        cookie = f"admin_session={login.cookies['admin_session']}"
        body = {"roomKey": "1-3001", "notifyScope": "none",
                "fields": {"landlord": "康", "layout": "单间", "price": 1000,
                           "status": "available"}}
        h = FakeHandler("/admin/api/house/houses", body, cookie=cookie)
        self.assertTrue(aw.route_request(h, "POST", "/admin/api/house/houses", admin))
        self.assertEqual(h.status, 200)
        self.assertEqual(store.get_house("1-3001")["price"], 1000)
        dup = FakeHandler("/admin/api/house/houses", body, cookie=cookie)
        aw.route_request(dup, "POST", "/admin/api/house/houses", admin)
        self.assertEqual(dup.status, 400)
        self.assertEqual(dup.json_body()["error"], "exists")

    def test_house_delete_is_permanent_and_restore_is_gone(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        auth = aauth.AdminAuth(tmp.name)
        store = hs.HouseStore(Path(tmp.name) / "house.db")
        self.addCleanup(store.close)
        store.upsert_house({"roomKey": "1-2059", "roomNo": "2059", "tower": 1,
                            "landlord": "康", "layout": "单间", "price": 1000,
                            "status": "available"}, operator="t")
        hub = FakeHub({})
        admin = type("A", (), {"auth": auth, "sys": None, "meter": None,
                               "house": ahou.HouseConsole(store), "hub": hub})()
        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", admin)
        cookie = f"admin_session={login.cookies['admin_session']}"
        before = len(store.pending_outbox(500))
        h = FakeHandler("/admin/api/house/houses/1-2059/delete",
                        {"notifyScope": "none"}, cookie=cookie)
        self.assertTrue(aw.route_request(h, "POST", "/admin/api/house/houses/1-2059/delete", admin))
        self.assertEqual(h.status, 200)
        self.assertIsNone(store.get_house("1-2059"))
        self.assertEqual(hub.broadcast_calls, [])
        self.assertEqual(len(store.pending_outbox(500)), before)
        h2 = FakeHandler("/admin/api/house/houses/1-2059/restore", {}, cookie=cookie)
        self.assertTrue(aw.route_request(h2, "POST", "/admin/api/house/houses/1-2059/restore", admin))
        self.assertEqual(h2.status, 410)
        self.assertEqual(h2.json_body()["error"], "recycle_bin_removed")

    def test_house_media_route_serves_inline_and_range(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        auth = aauth.AdminAuth(tmp.name)
        store = hs.HouseStore(Path(tmp.name) / "house.db")
        self.addCleanup(store.close)
        rel = store.media.save_house_media("1-2059", "a.jpg", b"0123456789")
        self.assertEqual(rel, "houses/1-2059/a.jpg")
        admin = type("A", (), {"auth": auth, "sys": None, "meter": None,
                               "house": ahou.HouseConsole(store), "hub": FakeHub({})})()
        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", admin)
        cookie = f"admin_session={login.cookies['admin_session']}"
        h = FakeHandler("/admin/api/house/media/1-2059/a.jpg", cookie=cookie)
        self.assertTrue(aw.route_request(h, "GET", "/admin/api/house/media/1-2059/a.jpg", admin))
        self.assertEqual(h.status, 200)
        self.assertEqual(h._buf.getvalue(), b"0123456789")
        self.assertEqual(h.sent.get("Content-Type"), "image/jpeg")
        r = FakeHandler("/admin/api/house/media/1-2059/a.jpg", cookie=cookie,
                        headers={"Range": "bytes=2-4"})
        self.assertTrue(aw.route_request(r, "GET", "/admin/api/house/media/1-2059/a.jpg", admin))
        self.assertEqual(r.status, 206)
        self.assertEqual(r._buf.getvalue(), b"234")
        self.assertEqual(r.sent.get("Content-Range"), "bytes 2-4/10")
        missing = FakeHandler("/admin/api/house/media/1-2059/none.jpg", cookie=cookie)
        self.assertTrue(aw.route_request(missing, "GET", "/admin/api/house/media/1-2059/none.jpg", admin))
        self.assertEqual(missing.status, 404)

    def test_non_admin_path_returns_false(self) -> None:
        self.assertFalse(aw.route_request(FakeHandler("/api/meter/health"), "GET",
                                          "/api/meter/health", self._admin()))


class ReminderBoardTests(unittest.TestCase):
    def test_business_and_todo_split(self) -> None:
        now = time.time()
        users = {"tk1": {"username": "涛", "reminders": {"dev1": [
            {"id": "biz-rent-1", "module": "business", "title": "收租提醒",
             "body": "1-101 本月租金", "due_at": now + 3600},
            {"id": "todo-1", "module": "todo", "title": "待办提醒",
             "body": "换门锁", "due_at": now - 10},
        ]}}}
        hub = FakeHub(users)
        pc = apush.PushConsole(hub, None)
        biz = pc.reminder_board("business")
        self.assertTrue(biz["ok"])
        self.assertEqual(biz["summary"]["total"], 1)
        self.assertEqual(biz["summary"]["upcoming"], 1)
        self.assertEqual(biz["items"][0]["title"], "收租提醒")
        todo = pc.reminder_board("todo")
        self.assertEqual(todo["summary"]["total"], 1)
        self.assertEqual(todo["items"][0]["status"], "due")


class PushAdminOnlyTests(unittest.TestCase):
    """b64：后台所有测试推送只发管理员；模板支持逐条测试。"""

    def _build(self, with_admin=True):
        users = {
            "hub-admin": {"username": "涛", "role": "admin",
                          "prefs": {"enabled": True, "modules": {"meter": True}}},
            "hub-normal": {"username": "小李", "role": "user",
                           "prefs": {"enabled": True, "modules": {"meter": True}}},
        }
        if not with_admin:
            users["hub-admin"]["role"] = "user"
        hub = FakeHub(users)
        return hub, apush.PushConsole(hub, None)

    def test_bark_test_ignores_payload_and_only_goes_to_admin(self):
        hub, pc = self._build()
        res = pc.test_bark({"userToken": "hub-normal"})
        self.assertTrue(res["ok"])
        self.assertEqual([c["token"] for c in hub.test_calls], ["hub-admin"])
        self.assertEqual(res["recipients"][0]["username"], "涛")

    def test_wechat_and_wecom_tests_only_go_to_admin(self):
        hub, pc = self._build()
        pc.test_wechat({"userToken": "hub-normal"})
        pc.wecom_test({"touser": "hub-normal"})
        self.assertEqual([c["token"] for c in hub.test_calls],
                         ["hub-admin", "hub-admin"])

    def test_no_admin_does_not_fall_back_to_normal_user(self):
        hub, pc = self._build(with_admin=False)
        res = pc.test_bark({})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "no_admin")
        self.assertEqual(hub.test_calls, [])

    def test_template_test_key_and_channel(self):
        hub, pc = self._build()
        res = pc.test_template({"key": "meter:low", "channel": "wechat"})
        self.assertTrue(res["ok"])
        self.assertEqual(hub.test_calls, [{"token": "hub-admin", "module": "meter",
                                           "event": "low", "channel": "wechat"}])
        self.assertEqual((res["module"], res["event"], res["channel"]),
                         ("meter", "low", "wechat"))

    def test_template_test_rejects_bad_input(self):
        _, pc = self._build()
        self.assertEqual(pc.test_template({"key": "meter"})["error"], "bad_template_key")
        self.assertEqual(pc.test_template({"key": "meter:low", "channel": "sms"})["error"],
                         "bad_channel")

    def test_set_user_writes_push_permission_not_bark_switch(self):
        hub, pc = self._build()
        calls = []
        hub.set_prefs = lambda token, **kw: (calls.append((token, kw)) or ({"ok": True}, None))
        res = pc.set_user("hub-normal", push_enabled=False)
        self.assertTrue(res["ok"])
        self.assertEqual(calls[0][0], "hub-normal")
        self.assertIs(calls[0][1].get("push_enabled"), False)
        self.assertNotIn("enabled", calls[0][1])


class UserListMergeTests(unittest.TestCase):
    """纯 App 租户不能在“全部用户”里重复出现，也不能在 Bark 通道里假移除。"""

    def _build(self):
        tenants = {
            "tenant-pc-8f32de1d2effe417e4022dce2385cac9ce11f489aa6ddd3e": {
                "username": "PC端", "device": "Windows", "enabled": False,
                "house_access": True, "notify_user_token": "",
                "created_at": "2026-12-04T13:22:01+0800",
                "updated_at": "2026-12-04T13:22:01+0800",
            },
        }
        meter = type("M", (), {"store": FakeMeterStore(tenants, {"tenants": {}}, {})})()
        hub = FakeHub({})
        return hub, apush.PushConsole(hub, meter), tenants

    def test_tenant_only_user_is_marked_unbound_and_listed_once(self):
        _, pc, _ = self._build()
        doc = pc.overview()
        rows = [x for x in doc["users"] if x["username"] == "PC端"]
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["notifyBound"])
        self.assertEqual(rows[0]["tokenMasked"], apush._mask(
            "tenant-pc-8f32de1d2effe417e4022dce2385cac9ce11f489aa6ddd3e"))
        self.assertEqual(rows[0]["tenantTokenMasked"], rows[0]["tokenMasked"])
        self.assertEqual(rows[0]["devicesCount"], 0)
        self.assertEqual(doc["summary"]["devices"], 0)

    def test_remove_bark_user_on_tenant_only_is_idempotent(self):
        hub, pc, tenants = self._build()
        res = pc.remove_bark_user("tenant-pc-8f32de1d2effe417e4022dce2385cac9ce11f489aa6ddd3e")
        self.assertTrue(res["ok"])
        self.assertEqual(res["removed"], 0)
        self.assertIn("tenant-pc-8f32de1d2effe417e4022dce2385cac9ce11f489aa6ddd3e", tenants)
        self.assertFalse(hub.users)

    def test_remove_bark_user_still_clears_real_devices(self):
        hub = FakeHub({"hub-1": {"username": "涛", "devices": [{"device_id": "d1"}]}})
        pc = apush.PushConsole(hub, None)
        res = pc.remove_bark_user("hub-1")
        self.assertTrue(res["ok"])
        self.assertEqual(hub.users["hub-1"]["devices"], [])

    def test_unknown_bark_user_still_rejected(self):
        _, pc, _ = self._build()
        self.assertFalse(pc.remove_bark_user("nope")["ok"])


class MeterDetailRoomTests(unittest.TestCase):
    """b64：后台电表明细的自动房号、最后抄表时间和手动改房号。"""

    def setUp(self):
        tenants = {
            "tok_room": {
                "enabled": True, "device": "iPhone-房号",
                "settings": {"openId": "oid", "lowThreshold": 30,
                             "pollIntervalSeconds": 3600, "pollMode": "fixed",
                             "fixedPollTime": "08:30"},
                "meters": [{"uid": "011064", "room": ""},
                           {"uid": "012334", "room": "1座2334上"}],
                "notify_user_token": "hub-room",
            },
        }
        state = {"tenants": {"tok_room": {"meters": {
            "011064": {"shengyu": 5, "leiji": 30, "zhuangtai": "正常",
                       "shijian": "2026-11-30 10:20:00"},
            "012334": {"shengyu": 50, "leiji": 80, "zhuangtai": "正常",
                       "shijian": "2026-11-30 11:00:00"},
        }}}}
        self.store = FakeMeterStore(tenants, state, {})
        self.hub = FakeHub({"hub-room": {"username": "涛"}})
        self.mc = amet.MeterConsole(self.store, self.hub)

    def test_detail_auto_room_and_last_read(self):
        t = self.mc.tenants()["tenants"][0]
        row = next(m for m in t["meters"] if m["uid"] == "011064")
        self.assertEqual(row["roomAuto"], "1座1043A")
        self.assertEqual(row["room"], "1座1043A")
        self.assertEqual(row["roomSource"], "auto")
        self.assertEqual(row["lastReadAt"], "2026-11-30 10:20:00")
        manual = next(m for m in t["meters"] if m["uid"] == "012334")
        self.assertEqual(manual["room"], "1座2334上")
        self.assertEqual(manual["roomManual"], "1座2334上")
        self.assertEqual(manual["roomSource"], "manual")

    def test_settings_expose_poll_mode(self):
        s = self.mc.tenants()["tenants"][0]["settings"]
        self.assertEqual(s["pollMode"], "fixed")
        self.assertEqual(s["fixedPollTime"], "08:30")

    def test_set_room_manual_and_clear(self):
        res = self.mc.set_meter_room("tok_room", "011064", "1座1043A手改")
        self.assertTrue(res["ok"])
        self.assertEqual(res["roomManual"], "1座1043A手改")
        self.assertEqual(res["room"], "1座1043A手改")
        res2 = self.mc.set_meter_room("tok_room", "011064", "")
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["roomManual"], "")
        self.assertEqual(res2["room"], "1座1043A")
        self.assertEqual(res2["roomSource"], "auto")

    def test_set_room_uid_is_cleared(self):
        res = self.mc.set_meter_room("tok_room", "011064", "011064")
        self.assertTrue(res["ok"])
        self.assertEqual(res["roomManual"], "")
        self.assertEqual(res["room"], "1座1043A")


if __name__ == "__main__":
    unittest.main()
