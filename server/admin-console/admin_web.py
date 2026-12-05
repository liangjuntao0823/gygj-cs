#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公寓管家 · 管理后台 —— HTTP 路由装配（admin_web）
=================================================
挂载在现有 8082 CloudHandler 下，独立于 App 业务 Bearer 令牌的会话鉴权：
- 除登录接口与静态页外，所有 /admin/api/* 都需 Cookie `admin_session`。
- 后端模块实例由 ctx.admin 注入（auth / sys / meter / house / hub），便于单测替换。

通知范围选择（涉及 App 端的改动）：
- 请求体可带 notifyScope: "none" | "self" | "all"；
  * self：推给对应绑定用户（电表账户操作用），需 notifyUser（hub userToken 或脱敏串）；
  * all：广播给所有参与该模块管理的用户（房源删除/改数据等）；
  * none：不推送。
- 模块归属：电表改动 module="meter"。
- 房源改动只写 outbox，由 house_api.deliver_pending 统一投递；后台不再二次直推。
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.parse
from pathlib import Path
from typing import Any

log = logging.getLogger("admin-web")

PREFIX = "/admin"
SESSION_COOKIE = "admin_session"


# ---------------------------------------------------------------------------
# 小工具（与 handler 解耦，单测可直接调用）
# ---------------------------------------------------------------------------

def _cookies(handler: Any) -> dict[str, str]:
    raw = handler.headers.get("Cookie", "")
    out: dict[str, str] = {}
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _send_json(handler: Any, status: int, obj: dict[str, Any],
               cookies: dict[str, str] | None = None) -> None:
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    if cookies is not None:
        for k, v in cookies.items():
            handler.send_header("Set-Cookie", f"{k}={v}; Path=/; HttpOnly; SameSite=Lax")
    handler.end_headers()
    handler.wfile.write(body)


def _send_file(handler: Any, status: int, body: bytes, filename: str,
               content_type: str) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header(
        "Content-Disposition",
        f"attachment; filename*=UTF-8''{urllib.parse.quote(filename)}")
    handler.end_headers()
    handler.wfile.write(body)


def _send_inline_file(handler: Any, status: int, body: bytes, filename: str,
                      content_type: str) -> None:
    """浏览器内联预览：图片/视频直接渲染，不触发下载；视频支持 Range 以便拖进度/取首帧。"""
    total = len(body)
    start, end = 0, total - 1
    partial = False
    range_header = handler.headers.get("Range", "")
    if range_header.startswith("bytes=") and total > 0:
        try:
            spec = range_header[len("bytes="):].split(",", 1)[0]
            a, _, b = spec.partition("-")
            if a:
                start = int(a)
                end = int(b) if b else total - 1
            elif b:
                start = max(0, total - int(b))
                end = total - 1
            if start <= end and start < total:
                end = min(end, total - 1)
                partial = True
            else:
                start, end = 0, total - 1
        except Exception:
            start, end, partial = 0, total - 1, False
    payload = body[start:end + 1] if partial else body
    handler.send_response(206 if partial else status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(payload)))
    handler.send_header("Accept-Ranges", "bytes")
    if partial:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{total}")
    handler.send_header(
        "Content-Disposition",
        f"inline; filename*=UTF-8''{urllib.parse.quote(filename)}")
    handler.send_header("Cache-Control", "private, max-age=300")
    handler.end_headers()
    handler.wfile.write(payload)


def _read_body(handler: Any) -> dict[str, Any]:
    try:
        length = int(handler.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = handler.rfile.read(min(length, 1_000_000))
        obj = json.loads(raw.decode("utf-8", "replace"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _notify(admin: Any, scope: str, module: str, title: str, body: str,
            notify_user: str = "", data: dict[str, Any] | None = None) -> dict[str, Any]:
    """按推送范围下发 Bark。返回投递摘要；hub 缺失时返回 not_configured。"""
    hub = getattr(admin, "hub", None)
    if hub is None:
        return {"sent": 0, "total": 0, "reason": "hub_unavailable"}
    scope = str(scope or "none")
    if scope == "none":
        return {"sent": 0, "total": 0, "reason": "not_requested"}
    if scope == "self":
        user_token = _resolve_user_token(admin, notify_user)
        if not user_token:
            return {"sent": 0, "total": 0, "reason": "user_not_found"}
        res = hub.dispatch(user_token, module, "admin_action", title, body, data=data)
        return {"sent": int(res.get("sent") or 0), "total": int(res.get("total") or 0),
                "reason": "dispatched"}
    # all：广播
    res = hub.broadcast(module, "admin_action", title, body, data=data)
    return {"sent": int(res.get("sent") or 0), "total": int(res.get("total") or 0),
            "reason": "broadcast"}


def _resolve_user_token(admin: Any, hint: str) -> str:
    """self 推送：hint 可能是 hub userToken 原文或 username，也可能是电表脱敏 token。"""
    hint = str(hint or "").strip()
    if not hint:
        return ""
    hub = getattr(admin, "hub", None)
    if hub is not None:
        user = hub.store.get_user(hint)
        if user is not None:
            return hint
        # 按用户名回查
        for token, u in hub.store.doc()["users"].items():
            if isinstance(u, dict) and str(u.get("username") or "") == hint:
                return token
    meter = getattr(admin, "meter", None)
    if meter is not None:
        full = meter.resolve_token(hint)
        if full:
            tenant = meter.store.load_tenants().get(full)
            if isinstance(tenant, dict):
                return str(tenant.get("notify_user_token") or "")
    return ""


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------

def _spawn_house_delivery(admin: Any, notify_scope: str) -> None:
    """后台房源写完后只触发 outbox 投递，不直接调用 hub 广播。"""
    if notify_scope == "none":
        return
    house = getattr(admin, "house", None)
    if house is None:
        return
    t = threading.Thread(target=house.deliver_pending, daemon=True)
    t.start()


def _audit_record(admin: Any, actor: str, action: str, target: str,
                  detail: str = "") -> None:
    """统一写后台操作日志；审计失败不能影响业务请求。"""
    board = getattr(admin, "sys", None)
    record = getattr(board, "record", None)
    if not callable(record):
        return
    try:
        record(actor, action, target, detail)
    except Exception:
        log.exception("write admin audit failed")


def _audit_write_request(admin: Any, actor: str, method: str, path: str) -> None:
    """记录已鉴权的后台写请求。只写路径与用途，绝不写密码、令牌、消息正文。"""
    if str(method or "").upper() in ("GET", "HEAD", "OPTIONS"):
        return
    if path in (PREFIX + "/api/sys/control", PREFIX + "/api/password"):
        return  # sys/control 由 SystemBoard 记录真实结果；改密单独记录
    rest = path[len(PREFIX + "/api/"):] if path.startswith(PREFIX + "/api/") else path
    action, target = "update", "后台设置"

    if rest == "config":
        target = "远程配置"
    elif rest == "meter/code/rotate":
        action, target = "rotate", "接入码"
    elif rest.startswith("meter/tenants/"):
        target = "电表值守"
    elif rest.startswith("house/users/"):
        target = "房源接入"
    elif rest == "house/houses":
        action, target = "create", "房源"
    elif rest.startswith("house/houses/"):
        tail = rest[len("house/houses/"):].strip("/")
        room = urllib.parse.unquote(tail.split("/")[0]) if tail else ""
        target = "房源 " + room if room else "房源"
        action = "delete" if tail.endswith("/delete") else "update"
    elif rest.startswith("push/users/"):
        if rest.endswith("/role"):
            target = "用户身份"
        elif rest.endswith("/prefs"):
            target = "用户推送设置"
        elif "/devices" in rest:
            target = "用户推送设备"
        else:
            target = "推送用户"
        action = "delete" if rest.endswith("/remove") else "update"
    elif rest.startswith("push/wecom/users/"):
        target = "企微接入"
        action = "delete" if rest.endswith("/remove") else "update"
    elif rest == "push/send" or rest.endswith("/test"):
        action, target = "send", "推送消息"
    elif rest.startswith("push/"):
        target = "推送设置"
    elif rest == "users" or rest.startswith("users/"):
        action, target = "delete", "App 用户"
    elif rest == "backup/create":
        action, target = "backup", "数据库备份"
    elif rest.startswith("backup/restore/"):
        action, target = "restore", "数据库备份"
    elif rest.startswith("backup/delete/"):
        action, target = "delete", "数据库备份"
    elif rest.startswith("backup/"):
        target = "数据库备份"

    _audit_record(admin, actor, action, target, f"{str(method).upper()} {path}")


def route_request(handler: Any, method: str, path: str, admin: Any) -> bool:
    """返回 True 表示已处理；False 表示路径不属于后台，交给上层 404。"""
    if not path.startswith(PREFIX):
        return False

    # 静态页
    if method == "GET" and path in (PREFIX, PREFIX + "/", PREFIX + "/index.html"):
        _serve_static(handler)
        return True

    if not path.startswith(PREFIX + "/api/"):
        return True

    # ---- 鉴权 ----
    auth = admin.auth
    cookies = _cookies(handler)
    token = cookies.get(SESSION_COOKIE, "")

    # 登录 / 退出 免鉴权
    if path == PREFIX + "/api/login" and method == "POST":
        body = _read_body(handler)
        res = auth.login(str(body.get("username") or ""), str(body.get("password") or ""))
        if res.get("ok"):
            _audit_record(admin, str(res.get("username") or body.get("username") or ""),
                          "login", "后台", "登录成功")
            _send_json(handler, 200, res,
                       cookies={SESSION_COOKIE: res["token"]})
        else:
            _audit_record(admin, str(body.get("username") or "unknown"),
                          "login", "后台", "登录失败")
            _send_json(handler, 401, res)
        return True

    if path == PREFIX + "/api/logout" and method == "POST":
        logout_user = auth.verify(token)
        auth.logout(token)
        if logout_user:
            _audit_record(admin, logout_user, "logout", "后台", "退出登录")
        _send_json(handler, 200, {"ok": True}, cookies={SESSION_COOKIE: ""})
        return True

    # 会话探针（公开）：未登录也返回 200，由前端决定展示登录页，避免 401 触发前端刷新循环
    if path == PREFIX + "/api/meta" and method == "GET":
        uname = auth.verify(token)
        if not uname:
            _send_json(handler, 200, {"ok": True, "authenticated": False,
                                      "username": None, "mustChange": False})
        else:
            _send_json(handler, 200, {"ok": True, "authenticated": True,
                                      "username": uname,
                                      "mustChange": auth.must_change(uname)})
        return True

    username = auth.verify(token)
    if not username:
        _send_json(handler, 401, {"ok": False, "error": "unauthorized"})
        return True

    _audit_write_request(admin, username, method, path)

    # 改密
    if path == PREFIX + "/api/password" and method == "POST":
        body = _read_body(handler)
        res = auth.change_password(token, str(body.get("newPassword") or ""))
        if res.get("ok"):
            _audit_record(admin, username, "password", "后台账号", "修改登录密码")
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 远程配置 / 获客分析 / 分享记录（后台与 App 同源）----
    if path == PREFIX + "/api/config" and method == "GET":
        _send_json(handler, 200, admin.house.config_get())
        return True
    if path == PREFIX + "/api/config" and method == "PUT":
        body = _read_body(handler)
        _send_json(handler, 200, admin.house.config_set(body))
        return True
    if path == PREFIX + "/api/share-stats" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        try:
            days = int((q.get("days") or ["30"])[0])
        except ValueError:
            days = 30
        _send_json(handler, 200, admin.house.share_stats(days))
        return True
    if path == PREFIX + "/api/share-records" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        try:
            limit = int((q.get("limit") or ["200"])[0])
        except ValueError:
            limit = 200
        _send_json(handler, 200, admin.house.share_records(limit))
        return True

    # ---- 服务器管理 ----
    if path == PREFIX + "/api/sys/overview" and method == "GET":
        _send_json(handler, 200, {"ok": True, "overview": admin.sys.overview()})
        return True
    if path == PREFIX + "/api/sys/services" and method == "GET":
        _send_json(handler, 200, {"ok": True, "services": admin.sys.services()})
        return True
    if path == PREFIX + "/api/sys/audit" and method == "GET":
        _send_json(handler, 200, {"ok": True, "audit": admin.sys.audit_log()})
        return True
    if path == PREFIX + "/api/sys/control" and method == "POST":
        body = _read_body(handler)
        res = admin.sys.control(str(body.get("unit") or ""),
                                str(body.get("action") or ""), username)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 电表值守 ----
    if path == PREFIX + "/api/meter/tenants" and method == "GET":
        _send_json(handler, 200, admin.meter.tenants())
        return True
    if path == PREFIX + "/api/meter/code" and method == "GET":
        _send_json(handler, 200, {"ok": True, **admin.meter.code_info()})
        return True
    if path == PREFIX + "/api/meter/code/rotate" and method == "POST":
        _send_json(handler, 200, {"ok": True, **admin.meter.rotate_code()})
        return True
    if path == PREFIX + "/api/meter/export" and method == "GET":
        data, fname = admin.meter.snapshot_export()
        _send_file(handler, 200, data, fname, "application/json; charset=utf-8")
        return True

    rest = path[len(PREFIX + "/api/meter/tenants"):]
    segs = [urllib.parse.unquote(s) for s in rest.strip("/").split("/") if s]
    if len(segs) == 1 and method == "DELETE":
        res = admin.meter.delete_tenant(segs[0])
        if res.get("ok"):
            _audit_record(admin, username, "delete", "电表值守账户",
                          f"移除账户 {res.get('username') or res.get('device') or segs[0]}"
                          f"（仅移出电表值守，不删登录账户与房源）")
        _send_json(handler, 200 if res.get("ok") else 404, res)
        return True
    if (len(segs) == 4 and segs[1] == "meters" and segs[3] == "history"
            and method == "GET"):
        res = admin.meter.meter_history(segs[0], segs[2])
        _send_json(handler, 200 if res.get("ok") else 404, res)
        return True
    if len(segs) == 4 and segs[1] == "meters" and segs[3] == "room" and method == "POST":
        body = _read_body(handler)
        res = admin.meter.set_meter_room(segs[0], segs[2], str(body.get("room") or ""))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 2 and segs[1] == "enabled":
        body = _read_body(handler)
        res = admin.meter.set_enabled(segs[0], bool(body.get("enabled")))
        if res.get("ok"):
            notify = _notify(admin, body.get("notifyScope", "self"), "meter",
                              "电表值守状态变更",
                              f"账户 {segs[0]} 值守已{'开启' if body.get('enabled') else '暂停'}",
                              body.get("notifyUser", ""), {"action": "set_enabled"})
            res["notify"] = notify
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 2 and segs[1] == "settings":
        body = _read_body(handler)
        res = admin.meter.update_settings(segs[0], body.get("settings") or {})
        if res.get("ok"):
            notify = _notify(admin, body.get("notifyScope", "self"), "meter",
                             "电表值守配置变更", f"账户 {segs[0]} 阈值/轮询已更新",
                             body.get("notifyUser", ""), {"action": "update_settings"})
            res["notify"] = notify
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 推送中心 ----
    if path == PREFIX + "/api/push/overview" and method == "GET":
        _send_json(handler, 200, admin.push.overview())
        return True

    if path == PREFIX + "/api/push/settings" and method == "GET":
        _send_json(handler, 200, admin.push.settings())
        return True
    if path == PREFIX + "/api/push/settings" and method == "POST":
        body = _read_body(handler)
        res = admin.push.save_settings(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/channels" and method == "GET":
        _send_json(handler, 200, admin.push.channels_status())
        return True
    if path == PREFIX + "/api/push/template/test" and method == "POST":
        body = _read_body(handler)
        res = admin.push.test_template(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/bark/test" and method == "POST":
        body = _read_body(handler)
        res = admin.push.test_bark(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/bark/users/remove" and method == "POST":
        body = _read_body(handler)
        res = admin.push.remove_bark_user(str(body.get("userToken") or ""))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/bark/devices/remove" and method == "POST":
        body = _read_body(handler)
        res = admin.push.remove_bark_device(str(body.get("userToken") or ""),
                                            str(body.get("deviceId") or ""))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/wechat/test" and method == "POST":
        body = _read_body(handler)
        res = admin.push.test_wechat(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path.startswith(PREFIX + "/api/push/wechat/users/") and path.endswith("/remove") and method == "POST":
        token = urllib.parse.unquote(path[len(PREFIX + "/api/push/wechat/users/"):-len("/remove")].strip("/"))
        res = admin.push.remove_wechat_user(token)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path.startswith(PREFIX + "/api/push/wecom/users/") and path.endswith("/remove") and method == "POST":
        token = urllib.parse.unquote(path[len(PREFIX + "/api/push/wecom/users/"):-len("/remove")].strip("/"))
        res = admin.push.remove_wecom_user(token)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/wecom" and method == "GET":
        _send_json(handler, 200, admin.push.wecom_info())
        return True
    if path == PREFIX + "/api/push/wecom" and method == "POST":
        body = _read_body(handler)
        res = admin.push.save_wecom(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/wecom/qr" and method == "GET":
        res = admin.push.wecom_qr()
        _send_json(handler, 200 if res.get("ok") else 404, res)
        return True
    if path == PREFIX + "/api/push/wecom/test" and method == "POST":
        body = _read_body(handler)
        res = admin.push.wecom_test(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path.startswith(PREFIX + "/api/push/wecom/users/") and method == "POST":
        token = urllib.parse.unquote(path[len(PREFIX + "/api/push/wecom/users/"):].strip("/"))
        body = _read_body(handler)
        res = admin.push.set_wecom_user(token, body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    if path == PREFIX + "/api/push/reminders" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        module = str((q.get("module") or ["todo"])[0])[:20]
        _send_json(handler, 200, admin.push.reminder_board(module))
        return True
    if path == PREFIX + "/api/push/send" and method == "POST":
        body = _read_body(handler)
        res = admin.push.send_custom(body.get("userToken"), body.get("deviceIds"),
                                     body.get("title"), body.get("body"),
                                     body.get("channels"))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # b42：定向推送 / 服务器备份完成通知
    if path == PREFIX + "/api/push/backup-notify" and method == "GET":
        _send_json(handler, 200, admin.push.backup_notify_settings())
        return True
    if path == PREFIX + "/api/push/backup-notify" and method == "POST":
        body = _read_body(handler)
        res = admin.push.save_backup_notify(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/backup-notify/test" and method == "POST":
        latest = admin.backup.list().get("items") or []
        item = latest[0] if latest else {"name": "manual-test.db", "size": 0, "stats": {}}
        res = admin.push.send_backup_notice(item, test=True)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- b54：用户管理：删除 App 用户并撤销全部令牌 ----
    if path.startswith(PREFIX + "/api/users/") and method == "DELETE":
        token = urllib.parse.unquote(path[len(PREFIX + "/api/users/"):].strip("/"))
        res = admin.push.delete_user(token)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    rest = path[len(PREFIX + "/api/push"):]
    segs = [urllib.parse.unquote(s) for s in rest.strip("/").split("/") if s]
    if len(segs) == 3 and segs[0] == "users" and segs[2] == "role" and method == "POST":
        body = _read_body(handler)
        res = admin.push.set_user_role(segs[1], body.get("role"))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 3 and segs[0] == "users" and segs[2] == "prefs" and method == "POST":
        body = _read_body(handler)
        push_enabled = body["pushEnabled"] if "pushEnabled" in body else body.get("enabled")
        res = admin.push.set_user(segs[1], push_enabled=push_enabled,
                                  modules=body.get("modules"))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 4 and segs[0] == "users" and segs[2] == "devices" and method == "POST":
        body = _read_body(handler)
        res = admin.push.set_device(segs[1], segs[3], enabled=body.get("enabled"),
                                    modules=body.get("modules"), name=body.get("name"))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 5 and segs[0] == "users" and segs[2] == "devices" \
            and segs[4] == "remove" and method == "POST":
        res = admin.push.remove_device(segs[1], segs[3])
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 数据库备份与还原 ----
    if path == PREFIX + "/api/backup/list" and method == "GET":
        _send_json(handler, 200, admin.backup.list())
        return True
    if path == PREFIX + "/api/backup/create" and method == "POST":
        res = admin.backup.create()
        if res.get("ok"):
            # b42：按后台“服务器数据备份通知”接收人发 Bark；未启用/未选人不发。
            try:
                res["notify"] = admin.push.send_backup_notice(res.get("item") or {})
            except Exception as e:
                res["notify"] = {"ok": False, "reason": "exception", "error": str(e)}
        _send_json(handler, 200, res)
        return True
    rest = path[len(PREFIX + "/api/backup"):]
    segs = [urllib.parse.unquote(s) for s in rest.strip("/").split("/") if s]
    if len(segs) == 2 and segs[0] == "restore" and method == "POST":
        body = _read_body(handler)
        res = admin.backup.restore(segs[1], actor=str(body.get("actor") or "涛"))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 2 and segs[0] == "download" and method == "GET":
        data = admin.backup.read(segs[1])
        if data:
            _send_file(handler, 200, data, segs[1], "application/x-sqlite3")
        else:
            _send_json(handler, 404, {"ok": False, "error": "backup_not_found"})
        return True
    if len(segs) == 2 and segs[0] == "delete" and method == "POST":
        ok = admin.backup.delete(segs[1])
        _send_json(handler, 200 if ok else 404, {"ok": ok})
        return True

    # ---- 房源板块接入用户 ----
    if path == PREFIX + "/api/house/users" and method == "GET":
        _send_json(handler, 200, admin.push.house_users())
        return True
    rest = path[len(PREFIX + "/api/house/users"):]
    segs = [urllib.parse.unquote(s) for s in rest.strip("/").split("/") if s]
    if len(segs) == 2 and segs[1] == "access" and method == "POST":
        body = _read_body(handler)
        res = admin.push.set_house_access(segs[0], bool(body.get("enabled")))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 房源管理 ----
    if path == PREFIX + "/api/house/export" and method == "GET":
        q = urllib.parse.urlparse(handler.path).query
        fmt = "csv" if "format=csv" in q else "json"
        data, fname = (admin.house.export_csv() if fmt == "csv"
                       else admin.house.export_json())
        ctype = "text/csv; charset=utf-8" if fmt == "csv" else "application/json; charset=utf-8"
        _send_file(handler, 200, data, fname, ctype)
        return True
    if path.startswith(PREFIX + "/api/house/media/"):
        if method != "GET":
            _send_json(handler, 405, {"ok": False, "error": "method_not_allowed"})
            return True
        rest = path[len(PREFIX + "/api/house/media/"):]
        segs = [urllib.parse.unquote(s) for s in rest.strip("/").split("/") if s]
        if len(segs) != 2:
            _send_json(handler, 404, {"ok": False, "error": "not_found"})
            return True
        body, ctype = admin.house.media_bytes(segs[0], segs[1])
        if body is None:
            _send_json(handler, 404, {"ok": False, "error": "not_found"})
        else:
            _send_inline_file(handler, 200, body, segs[1], ctype or "application/octet-stream")
        return True

    if path == PREFIX + "/api/house/houses" and method == "GET":
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        def _int(name: str, default: int) -> int:
            try:
                return int((qs.get(name) or [str(default)])[0])
            except (TypeError, ValueError):
                return default
        _send_json(handler, 200, admin.house.list(
            q=(qs.get("q") or [""])[0], tower=(qs.get("tower") or [""])[0],
            status=(qs.get("status") or [""])[0],
            page=_int("page", 1), page_size=_int("limit", 0)))
        return True

    if path == PREFIX + "/api/house/houses" and method == "POST":
        body = _read_body(handler)
        room_key = str(body.get("roomKey") or "").strip()
        fields = body.get("fields") or {}
        if not room_key:
            _send_json(handler, 400, {"ok": False, "error": "room_key_required"})
            return True
        scope = str(body.get("notifyScope") or "all").lower()
        notify_user_token = ""
        if scope == "self":
            notify_user_token = _resolve_user_token(admin, body.get("notifyUser", ""))
            if not notify_user_token:
                scope = "none"
        res = admin.house.create(
            room_key, fields, notify_scope=scope, notify_user_token=notify_user_token)
        if res.get("ok"):
            _spawn_house_delivery(admin, scope)
            res["notify"] = {"queued": scope != "none", "scope": scope}
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    rest = path[len(PREFIX + "/api/house/houses"):]
    segs = [urllib.parse.unquote(s) for s in rest.strip("/").split("/") if s]
    if len(segs) == 1 and method == "GET":
        doc = admin.house.detail(segs[0])
        if doc is None:
            _send_json(handler, 404, {"ok": False, "error": "not_found"})
        else:
            _send_json(handler, 200, {"ok": True, "house": doc})
        return True
    if len(segs) == 1 and method == "PUT":
        body = _read_body(handler)
        scope = str(body.get("notifyScope") or "all").lower()
        notify_user_token = ""
        if scope == "self":
            notify_user_token = _resolve_user_token(admin, body.get("notifyUser", ""))
            if not notify_user_token:
                scope = "none"
        res = admin.house.update(
            segs[0], body.get("fields") or {},
            notify_scope=scope, notify_user_token=notify_user_token)
        if res.get("ok"):
            _spawn_house_delivery(admin, scope)
            res["notify"] = {"queued": scope != "none", "scope": scope}
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 2 and segs[1] == "delete" and method == "POST":
        body = _read_body(handler)
        scope = str(body.get("notifyScope") or "all").lower()
        notify_user_token = ""
        if scope == "self":
            notify_user_token = _resolve_user_token(admin, body.get("notifyUser", ""))
            if not notify_user_token:
                scope = "none"
        res = admin.house.delete(
            segs[0], notify_scope=scope, notify_user_token=notify_user_token)
        if res.get("ok"):
            _spawn_house_delivery(admin, scope)
            res["notify"] = {"queued": scope != "none", "scope": scope}
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 2 and segs[1] == "restore" and method == "POST":
        _send_json(handler, 410, {"ok": False, "error": "recycle_bin_removed",
                                  "note": "后台删除已改为永久删除，不再提供恢复"})
        return True
    if len(segs) == 2 and segs[1] == "ledger" and method == "GET":
        _send_json(handler, 200, {"ok": True, "ledger": admin.house.ledger(segs[0])})
        return True

    _send_json(handler, 404, {"ok": False, "error": "not_found"})
    return True


def _serve_static(handler: Any) -> None:
    static_dir = Path(__file__).resolve().parent / "admin_static"
    page = static_dir / "index.html"
    try:
        body = page.read_bytes()
    except OSError:
        body = b"<h1>admin console missing</h1>"
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Cache-Control", "no-store, max-age=0")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)
