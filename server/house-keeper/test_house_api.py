import base64
import io
import threading
import unittest

import house_api


class FakeStore:
    def __init__(self, items):
        self._items = items
        self.marked = []
        self.no_device_events = []

    def pending_outbox(self, limit=50):
        return list(self._items)

    def mark_outbox(self, outbox_id, status="sent"):
        self.marked.append((outbox_id, status))

    def note_notify_no_device(self, event_key):
        self.no_device_events.append(event_key)


class FakeHub:
    def __init__(self, result):
        self._result = result
        self.calls = []

    def broadcast(self, module, action, title, body,
                  exclude_device_id="", data=None, exclude_source_device_id="",
                  idem_key=None):
        self.calls.append({"kind": "broadcast", "module": module, "action": action,
                           "exclude": exclude_device_id,
                           "exclude_source": exclude_source_device_id, "data": data,
                           "idem_key": idem_key})
        return dict(self._result)

    def dispatch(self, user_token, module, event_type, title, body,
                 data=None, idem_key=None, level=None, subtitle="",
                 exclude_device_id="", exclude_source_device_id=""):
        self.calls.append({"kind": "dispatch", "user": user_token, "module": module,
                           "type": event_type, "data": data,
                           "exclude": exclude_device_id,
                           "exclude_source": exclude_source_device_id})
        return dict(self._result)


def _item(i, scope="all", token=""):
    return {"id": i, "action": "编辑保存", "title": "t", "body": "b",
            "data": {"notifyScope": scope, "notifyUserToken": token},
            "originDeviceId": "dev_x"}


class DeliverPendingTests(unittest.TestCase):
    def test_success_marks_sent(self):
        store = FakeStore([_item(1)])
        hub = FakeHub({"ok": True, "sent": 2, "total": 2})
        house_api.deliver_pending(store, hub)
        self.assertEqual(store.marked, [(1, "sent")])

    def test_no_device_marks_sent(self):
        store = FakeStore([_item(2)])
        hub = FakeHub({"ok": False, "sent": 0, "total": 0})
        house_api.deliver_pending(store, hub)
        self.assertEqual(store.marked, [(2, "sent")])
        self.assertEqual(len(store.no_device_events), 1)

    def test_all_failure_keeps_pending(self):
        store = FakeStore([_item(3)])
        hub = FakeHub({"ok": False, "sent": 0, "total": 2})
        house_api.deliver_pending(store, hub)
        self.assertEqual(store.marked, [])  # 不标记，等下轮重试

    def test_none_hub_is_noop(self):
        store = FakeStore([_item(4)])
        house_api.deliver_pending(store, None)
        self.assertEqual(store.marked, [])

    def test_none_scope_skips(self):
        store = FakeStore([_item(5, scope="none")])
        hub = FakeHub({"ok": True, "sent": 1, "total": 1})
        house_api.deliver_pending(store, hub)
        self.assertEqual(store.marked, [(5, "skipped")])
        self.assertEqual(hub.calls, [])

    def test_self_scope_dispatches_only_target(self):
        store = FakeStore([_item(6, scope="self", token="nt_target")])
        hub = FakeHub({"ok": True, "sent": 1, "total": 1})
        house_api.deliver_pending(store, hub)
        self.assertEqual(store.marked, [(6, "sent")])
        self.assertEqual(len(hub.calls), 1)
        self.assertEqual(hub.calls[0]["kind"], "dispatch")
        self.assertEqual(hub.calls[0]["user"], "nt_target")
        # v1.2：不再按编辑设备排除，编辑者本人也要收到远程推送。
        self.assertEqual(hub.calls[0]["exclude"], "")
        self.assertEqual(hub.calls[0]["exclude_source"], "")
        self.assertNotIn("notifyScope", hub.calls[0]["data"])
        self.assertNotIn("notifyUserToken", hub.calls[0]["data"])

    def test_all_scope_broadcast_does_not_exclude_editor(self):
        """v1.2：房源变更广播给所有接入用户，包含编辑者本人。"""
        store = FakeStore([_item(8)])
        hub = FakeHub({"ok": True, "sent": 2, "total": 2})
        house_api.deliver_pending(store, hub)
        self.assertEqual(store.marked, [(8, "sent")])
        self.assertEqual(hub.calls[0]["kind"], "broadcast")
        self.assertEqual(hub.calls[0]["exclude"], "")
        self.assertEqual(hub.calls[0]["exclude_source"], "")

    def test_self_scope_without_target_fails(self):
        store = FakeStore([_item(7, scope="self")])
        hub = FakeHub({"ok": True, "sent": 1, "total": 1})
        house_api.deliver_pending(store, hub)
        self.assertEqual(store.marked, [(7, "failed")])
        self.assertEqual(hub.calls, [])


class SlowStore(FakeStore):
    def __init__(self, items):
        super().__init__(items)
        self.started = threading.Event()
        self.release = threading.Event()

    def pending_outbox(self, limit=50):
        self.started.set()
        self.release.wait(timeout=1.0)
        return super().pending_outbox(limit)


class SingleFlightTests(unittest.TestCase):
    def test_two_callers_do_not_duplicate_same_outbox(self):
        store = SlowStore([_item(8)])
        hub = FakeHub({"ok": True, "sent": 1, "total": 1})
        t = threading.Thread(target=house_api.deliver_pending, args=(store, hub))
        t.start()
        self.assertTrue(store.started.wait(timeout=1.0))
        # 第一个投递者卡在 pending_outbox 查询里，第二个调用应直接返回
        house_api.deliver_pending(store, hub)
        store.release.set()
        t.join(timeout=2.0)
        self.assertEqual(store.marked, [(8, "sent")])
        self.assertEqual(len(hub.calls), 1)


class FakeAuthHandler:
    def __init__(self, tenant, body=None):
        self._tenant = tenant
        self._body = body or {}
        self.sent = []
        self.headers = {}

    def _read_json(self):
        return self._body

    def _require_auth(self):
        if self._tenant is None:
            self.sent.append((401, {"ok": False, "error": "unauthorized"}))
            return None
        return ("tok", self._tenant)

    def _send(self, obj, code):
        self.sent.append((code, obj))

    def send_response(self, code):
        self.sent.append((code, None))

    def send_header(self, key, value):
        pass

    def end_headers(self):
        pass

    class _W:
        def write(self, data):
            pass

    wfile = _W()


class FakeShareStore:
    class _Signer:
        def verify(self, token):
            return None

    share_signer = _Signer()

    def share_record_by_token(self, token):
        return None


class FakeLegacyStore:
    """b45：旧名片式分享地址 ?roomKey=&n=&p= 的回查桩。"""

    class _Signer:
        def verify(self, token):
            return None

    share_signer = _Signer()

    def __init__(self, rec):
        self.rec = rec
        self.visits = []

    def share_record_by_token(self, token):
        return None

    def share_record_latest_by_room(self, room_key):
        return self.rec

    def share_visit_add(self, **kw):
        self.visits.append(kw)

    def profile_get(self, owner):
        return {}

    def public_single(self, room_key, mode="masked"):
        return None


class FakeShareCreateStore:
    """b45：单房分享改回 ?roomKey=&n=&p= ，这里校验返回给 App 的 URL 形状。"""

    class _Signer:
        def expires(self, days):
            return 1893456000

        def sign(self, share_id, exp):
            return "tok"

        def verify(self, token):
            return None

    share_signer = _Signer()

    def __init__(self):
        self.url = ""

    def profile_get(self, owner):
        return {"name": "梁涛", "phone": "13288251132"}

    def share_records_add(self, **kw):
        self.added = kw
        return {"id": 9}

    def share_record_finalize(self, share_id, token, url, exp):
        self.url = url
        return {"id": share_id, "url": url}


class StatsStore:
    def stats(self):
        return {"total": 1}


class WriteStore:
    """b82：批量写回包必须逐条带 roomKey，失败项也不能丢。"""
    def __init__(self):
        self.calls = []

    def upsert_house(self, item, **kwargs):
        self.calls.append(item.get("roomKey"))
        if item.get("roomKey") == "1-bad":
            raise ValueError("bad fields")
        return {"roomKey": item.get("roomKey"), "revision": 1}


class HouseWriteRoomKeyTests(unittest.TestCase):
    def test_batch_each_result_has_room_key(self):
        body = {"operator": "A", "houses": [
            {"roomKey": "1-101", "roomNo": "1-101", "tower": 1, "price": 1000},
            {"roomKey": "1-bad", "roomNo": "1-bad", "tower": 1, "price": 1000},
        ]}
        h = FakeAuthHandler({"house_access": True}, body=body)
        store = WriteStore()
        done = house_api.route_request(h, "POST", "/api/house/houses:batch",
                                       store, None)
        self.assertTrue(done)
        code, obj = h.sent[0]
        self.assertEqual(code, 200)
        self.assertEqual([r.get("roomKey") for r in obj["results"]], ["1-101", "1-bad"])
        self.assertFalse(obj["results"][1]["ok"])


class HouseAuthTests(unittest.TestCase):
    def test_forbidden_when_no_house_access(self):
        h = FakeAuthHandler({"house_access": False})
        done = house_api.route_request(h, "GET", "/api/house/stats", StatsStore(), None)
        self.assertTrue(done)
        self.assertEqual(h.sent[0][0], 403)
        self.assertEqual(h.sent[0][1]["error"], "forbidden")

    def test_allowed_when_default_authorized(self):
        h = FakeAuthHandler({"enabled": True})
        done = house_api.route_request(h, "GET", "/api/house/stats", StatsStore(), None)
        self.assertTrue(done)
        self.assertEqual(h.sent[0][0], 200)

    def test_unauthorized_returns_401(self):
        h = FakeAuthHandler(None)
        done = house_api.route_request(h, "GET", "/api/house/stats", StatsStore(), None)
        self.assertTrue(done)
        self.assertEqual(h.sent[0][0], 401)

    def test_short_link_path_is_accepted(self):
        # b44 回归：/s/<token> 不属 API 前缀，入口不能提前 return False。
        h = FakeAuthHandler(None)
        h.path = "/s/bogus"
        done = house_api.route_request(h, "GET", "/s/bogus", FakeShareStore(), None)
        self.assertTrue(done)
        self.assertEqual(h.sent[0][0], 410)


class LegacyShareLinkTests(unittest.TestCase):
    def _handler(self, path):
        h = FakeAuthHandler(None)
        h.path = path
        return h

    def test_legacy_room_key_link_renders(self):
        store = FakeLegacyStore({"id": 7, "token": "tok", "kind": "single",
                                 "roomKey": "1-0123测试", "mode": "masked",
                                 "owner": "", "name": "梁涛",
                                 "phone": "13288251132", "revoked": 0,
                                 "expiresAt": 0})
        h = self._handler("/api/public/h5?roomKey=1-0123%E6%B5%8B%E8%AF%95&n=%E6%A2%81%E6%B6%9B&p=13288251132")
        done = house_api.route_request(h, "GET", "/api/public/h5", store, None)
        self.assertTrue(done)
        codes = [c for c, _ in h.sent]
        self.assertIn(200, codes)
        self.assertEqual(len(store.visits), 1)
        self.assertEqual(store.visits[0]["room_key"], "1-0123测试")

    def test_legacy_room_key_without_record_denied(self):
        store = FakeLegacyStore(None)
        h = self._handler("/api/public/h5?roomKey=1-9999")
        done = house_api.route_request(h, "GET", "/api/public/h5", store, None)
        self.assertTrue(done)
        self.assertEqual(h.sent[0][0], 410)

    def test_legacy_room_key_revoked_denied(self):
        store = FakeLegacyStore({"id": 8, "token": "tok", "kind": "single",
                                 "roomKey": "1-0123", "mode": "masked",
                                 "revoked": 1, "expiresAt": 0})
        h = self._handler("/api/public/h5?roomKey=1-0123")
        done = house_api.route_request(h, "GET", "/api/public/h5", store, None)
        self.assertTrue(done)
        self.assertEqual(h.sent[0][0], 410)


class ShareCreateUrlTests(unittest.TestCase):
    def test_single_share_uses_legacy_room_key_url(self):
        store = FakeShareCreateStore()
        h = FakeAuthHandler({"house_access": True})
        h.path = "/api/house/share/create"
        h.headers = {"Host": "114.132.93.85:8082"}
        h._read_json = lambda: {"kind": "single", "roomKey": "1-0123测试",
                                "name": "梁涛", "phone": "13288251132"}
        done = house_api.route_request(h, "POST", "/api/house/share/create", store, None)
        self.assertTrue(done)
        url = store.url
        self.assertIn("/api/public/h5?roomKey=", url)
        self.assertIn("n=%E6%A2%81%E6%B6%9B", url)
        self.assertIn("p=13288251132", url)
        self.assertNotIn("/s/", url)

    def test_public_origin_overrides_request_host(self):
        store = FakeShareCreateStore()
        h = FakeAuthHandler({"house_access": True})
        h.path = "/api/house/share/create"
        h.headers = {"Host": "114.132.93.85:8082"}
        h._read_json = lambda: {"kind": "single", "roomKey": "1-0123测试",
                                "name": "梁涛", "phone": "13288251132"}
        old = house_api.PUBLIC_ORIGIN
        house_api.PUBLIC_ORIGIN = "http://114.132.93.85"
        try:
            house_api.route_request(h, "POST", "/api/house/share/create", store, None)
        finally:
            house_api.PUBLIC_ORIGIN = old
        self.assertTrue(store.url.startswith("http://114.132.93.85/api/public/h5?roomKey="))
        self.assertNotIn(":8082", store.url)

    def test_collection_share_keeps_short_link(self):
        store = FakeShareCreateStore()
        h = FakeAuthHandler({"house_access": True})
        h.path = "/api/house/share/create"
        h.headers = {"Host": "114.132.93.85:8082"}
        h._read_json = lambda: {"kind": "collection", "roomKeys": ["1-1", "2-2"]}
        house_api.route_request(h, "POST", "/api/house/share/create", store, None)
        self.assertIn("/s/tok", store.url)


class SpeedTestRouteTests(unittest.TestCase):
    def _handler(self, body=b"", path="/api/house/speedtest?bytes=24576", tenant=None):
        h = FakeAuthHandler(tenant if tenant is not None else {"house_access": True})
        h.path = path
        h.headers = {"Content-Length": str(len(body))} if body else {}
        h.rfile = io.BytesIO(body)
        return h

    def test_get_returns_requested_bytes(self):
        h = self._handler(path="/api/house/speedtest?bytes=4096")
        done = house_api.route_request(h, "GET", "/api/house/speedtest", None, None)
        self.assertTrue(done)
        code, obj = h.sent[0]
        self.assertEqual(code, 200)
        self.assertEqual(obj["bytes"], 4096)
        self.assertEqual(len(base64.b64decode(obj["data"])), 4096)

    def test_post_accepts_raw_body(self):
        h = self._handler(body=b"x" * 2048)
        done = house_api.route_request(h, "POST", "/api/house/speedtest", None, None)
        self.assertTrue(done)
        self.assertEqual(h.sent[0], (200, {"ok": True, "bytes": 2048}))

    def test_post_rejects_oversize(self):
        h = self._handler(body=b"x" * 123)
        h.headers["Content-Length"] = "65537"
        done = house_api.route_request(h, "POST", "/api/house/speedtest", None, None)
        self.assertTrue(done)
        self.assertEqual(h.sent[0][0], 413)

    def test_requires_auth(self):
        h = self._handler(tenant=None)
        h._tenant = None
        done = house_api.route_request(h, "GET", "/api/house/speedtest", None, None)
        self.assertTrue(done)
        self.assertEqual(h.sent[0][0], 401)


if __name__ == "__main__":
    unittest.main()
