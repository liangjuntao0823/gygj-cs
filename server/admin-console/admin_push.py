#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公寓管家 · 管理后台 —— 推送中心 / 房源板块接入用户（admin_push）
================================================================
以 notify-hub 的用户/设备为唯一数据源，不另建表：
- 业务板块清单：system / meter / house / todo，并自动补上 prefs、设备、事件里出现的新板块；
- 用户级总开关与板块开关；
- 设备级总开关与「每台设备单独订阅哪些板块」；
- 房源板块接入用户：复用 meter tenants.json 的 house_access，后台可逐用户开关；
- 生效规则：业务板块准入（house_access）优先于推送中心开关。
"""

from __future__ import annotations

import time
from typing import Any

MODULES: list[dict[str, str]] = [
    {"key": "system", "name": "系统通道", "desc": "接入码、通道测试等系统级通知"},
    {"key": "meter", "name": "电表值守", "desc": "低电量、拉闸、电表轮询异常"},
    {"key": "house", "name": "房源板块", "desc": "新增、修改、删除房源同步"},
    {"key": "todo", "name": "待办提醒", "desc": "待办事项到点提醒"},
    {"key": "business", "name": "经营提醒", "desc": "收租、租期到期、包租付租等经营事件"},
]

# b42：用户身份三档。当前只用于定向推送分组，不做任何功能权限限制。
ROLES: list[dict[str, str]] = [
    {"key": "admin", "name": "管理员"},
    {"key": "normal", "name": "普通用户"},
    {"key": "single", "name": "单一用户"},
]
ROLE_KEYS = {r["key"] for r in ROLES}
WX_PROVIDER_KEYS = ("serverChan", "pushPlus", "wxPusher", "miao")
WX_PROVIDER_NAMES = {
    "serverChan": "Server酱", "pushPlus": "PushPlus",
    "wxPusher": "WxPusher", "miao": "喵提醒",
}


def _mask(t: str, head: int = 6, tail: int = 4) -> str:
    t = str(t or "")
    if len(t) <= head + tail + 1:
        return "****" if t else ""
    return f"{t[:head]}…{t[-tail:]}"


def _enabled(v: Any, default: bool = True) -> bool:
    return default if v is None else bool(v)


def _role(user: Any) -> str:
    value = str((user or {}).get("role") or "normal") if isinstance(user, dict) else "normal"
    return value if value in ROLE_KEYS else "normal"


class PushConsole:
    def __init__(self, hub: Any, meter: Any) -> None:
        self.hub = hub
        self.meter = meter

    def admin_tokens(self) -> list[str]:
        """后台测试推送的唯一接收人：推送中心 role=admin；老数据没有 hub 角色时
        再从 tenants.json 的 role=admin 补一次。绝不回退到普通用户。"""
        if self.hub is None:
            return []
        tokens = [str(t) for t in self.hub.admin_tokens()]
        if tokens:
            return tokens
        users = self.hub.store.doc().get("users", {}) if self.hub is not None else {}
        tenants = self._tenants()
        fallback: list[str] = []
        for token, tenant in tenants.items():
            if not isinstance(tenant, dict) or _role(tenant) != "admin":
                continue
            linked = str(tenant.get("notify_user_token") or "")
            candidate = linked if isinstance(users.get(linked), dict) else str(token)
            if isinstance(users.get(candidate), dict) and candidate not in fallback:
                fallback.append(candidate)
        return fallback

    def admin_recipients(self) -> list[dict[str, str]]:
        users = self.hub.store.doc().get("users", {}) if self.hub is not None else {}
        return [{"token": t, "username": str((users.get(t) or {}).get("username") or "")}
                for t in self.admin_tokens()]

    # ---- 板块清单 ----
    def _catalog(self, users: list[dict[str, Any]]) -> list[dict[str, str]]:
        known = {m["key"]: dict(m) for m in MODULES}
        def add(key: str) -> None:
            key = str(key or "").strip()[:32]
            if key and key not in known:
                known[key] = {"key": key, "name": key, "desc": "动态接入的业务板块"}
        for u in users:
            prefs = u.get("prefs") if isinstance(u.get("prefs"), dict) else {}
            mods = prefs.get("modules") if isinstance(prefs.get("modules"), dict) else {}
            for k in mods:
                add(k)
            for d in u.get("devices", []):
                if not isinstance(d, dict):
                    continue
                mods = d.get("modules") if isinstance(d.get("modules"), dict) else {}
                for k in mods:
                    add(k)
            for ev in u.get("events", []):
                if isinstance(ev, dict):
                    add(ev.get("module", ""))
        return list(known.values())

    def _tenant_map(self) -> dict[str, dict[str, Any]]:
        if self.meter is None:
            return {}
        try:
            tenants = self.meter.store.load_tenants()
        except Exception:
            return {}
        out: dict[str, dict[str, Any]] = {}
        for token, tenant in (tenants or {}).items():
            if not isinstance(tenant, dict):
                continue
            nt = str(tenant.get("notify_user_token") or "")
            if not nt:
                continue
            access = tenant.get("house_access", True) is not False
            if nt in out:
                # 同一推送用户可能有多台设备/租户：任一租户关闭即按关闭，和服务端准入校验保持一致。
                out[nt]["house_access"] = bool(out[nt].get("house_access")) and access
                out[nt]["tenantTokens"].append(token)
            else:
                out[nt] = {"tenantToken": token, "house_access": access,
                           "tenantTokens": [token], **tenant}
        return out

    def _tenants(self) -> dict[str, dict[str, Any]]:
        """原始租户表；用户管理要把没有绑定推送的纯 App 用户也列出来。"""
        if self.meter is None:
            return {}
        try:
            rows = self.meter.store.load_tenants()
        except Exception:
            return {}
        return rows if isinstance(rows, dict) else {}

    def _modules_for_user(self, user: dict[str, Any]) -> dict[str, bool]:
        prefs = user.get("prefs") if isinstance(user.get("prefs"), dict) else {}
        mods = prefs.get("modules") if isinstance(prefs.get("modules"), dict) else {}
        return {m["key"]: mods.get(m["key"], True) is not False for m in MODULES}

    def overview(self) -> dict[str, Any]:
        hub = self.hub
        users = hub.store.doc().get("users", {}) if hub is not None else {}
        tenant_by_hub = self._tenant_map()
        tenants = self._tenants()
        catalog = self._catalog([u for u in users.values() if isinstance(u, dict)])
        module_counts = {m["key"]: 0 for m in catalog}
        items: list[dict[str, Any]] = []
        total_devices = 0
        hub_tokens: set[str] = set()
        for token, user in users.items():
            if not isinstance(user, dict):
                continue
            prefs = user.get("prefs") if isinstance(user.get("prefs"), dict) else {}
            push_enabled = prefs.get("pushEnabled", True) is not False
            bark_enabled = prefs.get("enabled", True) is not False
            user_enabled = push_enabled
            user_modules = self._modules_for_user(user)
            tenant = tenant_by_hub.get(str(token), {})
            if not tenant and isinstance(tenants.get(str(token)), dict):
                # 有些老租户没有写 notify_user_token，但令牌本身就是用户令牌。
                tenant = tenants.get(str(token), {})
            house_access = tenant.get("house_access", True) is not False if tenant else False
            devices: list[dict[str, Any]] = []
            for d in user.get("devices", []):
                if not isinstance(d, dict):
                    continue
                device_enabled = d.get("enabled", True) is not False
                raw_modules = d.get("modules") if isinstance(d.get("modules"), dict) else {}
                effective = {}
                for m in catalog:
                    key = m["key"]
                    allowed = (user_enabled and device_enabled
                               and user_modules.get(key, True)
                               and (raw_modules.get(key, True) is not False)
                               and (house_access if key == "house" else True))
                    effective[key] = bool(allowed)
                    if allowed:
                        module_counts[key] = module_counts.get(key, 0) + 1
                devices.append({
                    "deviceId": str(d.get("device_id") or ""),
                    "name": str(d.get("name") or ""),
                    "platform": str(d.get("platform") or ""),
                    "enabled": device_enabled,
                    "modules": {m["key"]: raw_modules.get(m["key"], True) is not False for m in catalog},
                    "effectiveModules": effective,
                    "keyMasked": d.get("keyMasked") or "",
                    "lastOkAt": float(d.get("last_ok_at") or 0),
                    "lastError": str(d.get("last_error") or ""),
                })
            total_devices += len(devices)
            hub_tokens.add(str(token))
            # b62：三通道各自的接入摘要，后台按通道分区展示；不返回任何密钥。
            wx_raw = user.get("wechat") if isinstance(user.get("wechat"), dict) else {}
            wx_providers_raw = (wx_raw.get("providers")
                                if isinstance(wx_raw.get("providers"), dict) else {})
            wx_providers = [{
                "key": k, "name": WX_PROVIDER_NAMES.get(k, k),
                "enabled": bool((wx_providers_raw.get(k) or {}).get("enabled")),
                "configured": bool(
                    hub is not None
                    and hub._wechat_provider_configured(k, wx_providers_raw.get(k) or {})),
            } for k in WX_PROVIDER_KEYS]
            wx_configured = any(x["enabled"] and x["configured"] for x in wx_providers)
            bark_last_ok = max([float(d.get("last_ok_at") or 0) for d in user.get("devices", [])
                                if isinstance(d, dict)] or [0])
            bark_error = next((str(d.get("last_error") or "") for d in user.get("devices", [])
                               if isinstance(d, dict) and d.get("last_error")), "")
            wecom_cfg = (hub._wecom_user_cfg(user)
                         if hub is not None and hasattr(hub, "_wecom_user_cfg") else {})
            try:
                ch_status = hub.channels_status(str(token)) if hub is not None else {"ok": False}
            except Exception:
                ch_status = {"ok": False}
            items.append({
                "userToken": str(token),
                "tokenMasked": _mask(str(token)),
                "username": str(user.get("username") or ""),
                "role": _role(user),
                "enabled": push_enabled,
                "pushEnabled": push_enabled,
                "barkEnabled": bark_enabled,
                "modules": user_modules,
                "houseAccess": bool(house_access),
                "hasTenant": bool(tenant),
                "notifyBound": True,
                # 老租户可能没写 notify_user_token，但令牌本身与推送用户相同；
                # 这时也要能用租户令牌和用户表对齐，避免再生成一条“未绑定”行。
                "tenantTokenMasked": _mask(str(tenant.get("tenantToken") or token)) if tenant else "",
                "wecom": wecom_cfg,
                "wechat": {
                    "enabled": bool(wx_raw.get("enabled")),
                    "configured": wx_configured,
                    "providers": wx_providers,
                    "lastOkAt": str(wx_raw.get("lastOkAt") or ""),
                    "lastError": str(wx_raw.get("lastError") or "")[:300],
                },
                "bark": {
                    "enabled": bark_enabled,
                    "configured": bool(devices),
                    "deviceCount": len(devices),
                    "lastOkAt": bark_last_ok,
                    "lastError": bark_error,
                },
                "channelStatus": ch_status,
                "devices": devices,
                "devicesCount": len(devices),
                "updatedAt": str(user.get("updated_at") or ""),
            })
        # 没有绑定推送的纯 App 用户（tenants.json 里有令牌、notify.json 没档案）
        # 也必须出现在用户管理里，否则后台看不到人、更没法删。
        for token, row in tenants.items():
            token = str(token)
            tenant = row if isinstance(row, dict) else {}
            linked = str(tenant.get("notify_user_token") or "")
            if token in hub_tokens or (linked and linked in hub_tokens):
                continue
            items.append({
                "userToken": token,
                "tokenMasked": _mask(token),
                "username": str(tenant.get("username") or tenant.get("name") or ""),
                "role": _role(tenant),
                "enabled": True,
                "pushEnabled": True,
                "barkEnabled": False,
                "modules": {m["key"]: True for m in catalog},
                "houseAccess": tenant.get("house_access", True) is not False,
                "hasTenant": True,
                # 只有 tenants.json、没有 notify.json 档案的纯 App 用户：
                # 不是 Bark/微信/企微的推送用户，不能显示成“推送权限开”，
                # 也不能在 Bark 通道里给一个“移除用户”按钮（没有东西可移除）。
                "notifyBound": False,
                "tenantTokenMasked": _mask(token),
                "wechat": {"enabled": False, "configured": False, "providers": [],
                           "lastOkAt": "", "lastError": ""},
                "bark": {"enabled": False, "configured": False, "deviceCount": 0,
                         "lastOkAt": 0, "lastError": ""},
                "channelStatus": {"ok": False},
                "devices": [],
                # 纯 App 租户没有推送接收设备；设备数只在“全部用户”行里由房源用户信息补显。
                "devicesCount": 0,
                "updatedAt": str(tenant.get("updated_at") or ""),
            })
        items.sort(key=lambda x: (not x["enabled"], x["username"]))
        channels: dict[str, dict[str, int]] = {}
        for key in ("bark", "wechat", "wecom"):
            rows = []
            for it in items:
                st = (it.get("channelStatus") or {}).get("channels") or []
                row = next((x for x in st if x.get("key") == key), None)
                if isinstance(row, dict):
                    rows.append(row)
            channels[key] = {
                "users": sum(1 for r in rows if r.get("configured")),
                "healthy": sum(1 for r in rows if r.get("state") == "green"),
                "unhealthy": sum(1 for r in rows if r.get("state") == "red"),
                "unconfigured": sum(1 for r in rows if r.get("state") == "gray"),
            }
        return {
            "ok": True,
            "modules": catalog,
            "roles": ROLES,
            "summary": {
                "users": len(items),
                "devices": total_devices,
                "enabledUsers": sum(1 for x in items if x["enabled"]),
                "houseUsers": sum(1 for x in items if x["houseAccess"]),
                "wecomUsers": sum(1 for x in items
                                  if isinstance(x.get("wecom"), dict)
                                  and x["wecom"].get("enabled")
                                  and x["wecom"].get("userId")),
                "wechatUsers": sum(1 for x in items
                                   if isinstance(x.get("wechat"), dict)
                                   and x["wechat"].get("configured")),
                "barkUsers": sum(1 for x in items
                                 if isinstance(x.get("bark"), dict)
                                 and x["bark"].get("configured")),
                "moduleDevices": module_counts,
            },
            "channels": channels,
            "users": items,
            "serverTime": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    # ---- 推送中心控制 ----
    def set_user(self, token: str, push_enabled: Any = None,
                 modules: dict | None = None, enabled: Any = None) -> dict[str, Any]:
        # enabled 仅为兼容旧调用；后台现在管理的是用户级推送权限 pushEnabled。
        if push_enabled is None and enabled is not None:
            push_enabled = enabled
        kwargs: dict[str, Any] = {}
        if push_enabled is not None:
            kwargs["push_enabled"] = bool(push_enabled)
        if isinstance(modules, dict):
            kwargs["modules"] = modules
        view, err = self.hub.set_prefs(str(token or ""), **kwargs)
        if err:
            return {"ok": False, "error": err}
        return {"ok": True, "user": view}

    def set_device(self, token: str, device_id: str, enabled: Any = None,
                   modules: dict | None = None, name: Any = None) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if enabled is not None:
            kwargs["enabled"] = bool(enabled)
        if isinstance(modules, dict):
            kwargs["modules"] = modules
        if name is not None:
            kwargs["name"] = name
        view, err = self.hub.set_device_prefs(str(token or ""), str(device_id or ""), **kwargs)
        if err:
            return {"ok": False, "error": err}
        return {"ok": True, "user": view}

    def remove_device(self, token: str, device_id: str) -> dict[str, Any]:
        view = self.hub.remove_device(str(token or ""), device_id=str(device_id or ""))
        if view is None:
            return {"ok": False, "error": "unauthorized"}
        return {"ok": True, "user": view}

    # ---- b45：经营 / 待办 板块的提醒清单 ----
    def reminder_board(self, module: str) -> dict[str, Any]:
        """按模块汇总各账号上报的到点提醒，供后台「经营」「待办事项」板块查看。"""
        module = str(module or "todo")[:32]
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        doc = self.hub.store.doc()
        now = time.time()
        items: list[dict[str, Any]] = []
        for token, user in (doc.get("users") or {}).items():
            if not isinstance(user, dict):
                continue
            all_rem = user.get("reminders")
            if not isinstance(all_rem, dict):
                continue
            seen_ids: set[str] = set()
            for src, lst in all_rem.items():
                if not isinstance(lst, list):
                    continue
                for r in lst:
                    if not isinstance(r, dict):
                        continue
                    if str(r.get("module") or "todo") != module:
                        continue
                    rid = str(r.get("id") or "")
                    if rid and rid in seen_ids:
                        continue
                    if rid:
                        seen_ids.add(rid)
                    try:
                        due = float(r.get("due_at") or 0)
                    except (TypeError, ValueError):
                        due = 0
                    sent_at = float(r.get("sent_at") or 0)
                    status = "sent" if sent_at else ("pending" if due > now else "due")
                    if r.get("status") == "failed_too_many_attempts":
                        status = "failed"
                    items.append({
                        "id": rid,
                        "userToken": str(token),
                        "username": str(user.get("username") or ""),
                        "title": str(r.get("title") or ""),
                        "body": str(r.get("body") or ""),
                        "dueAt": due,
                        "dueText": time.strftime("%Y-%m-%d %H:%M", time.localtime(due)) if due else "",
                        "sentAt": sent_at,
                        "status": status,
                        "source": str(src)[:80],
                    })
        items.sort(key=lambda x: (x["sentAt"] > 0, x["dueAt"] or 9e18))
        upcoming = [x for x in items if not x["sentAt"] and x["dueAt"] > now]
        return {
            "ok": True,
            "module": module,
            "summary": {
                "total": len(items),
                "upcoming": len(upcoming),
                "sent": sum(1 for x in items if x["sentAt"]),
                "due": sum(1 for x in items if x["status"] == "due"),
            },
            "items": items[:200],
        }

    # ---- 房源板块接入用户 ----
    def house_users(self) -> dict[str, Any]:
        if self.meter is None:
            return {"ok": False, "error": "meter_store_unavailable"}
        tenants = self.meter.store.load_tenants()
        items: list[dict[str, Any]] = []
        allowed = denied = bound = 0
        for token, tenant in (tenants or {}).items():
            if not isinstance(tenant, dict):
                continue
            access = tenant.get("house_access", True) is not False
            if access:
                allowed += 1
            else:
                denied += 1
            notify_token = str(tenant.get("notify_user_token") or "")
            hub_user = self.hub.store.get_user(notify_token) if notify_token else None
            if isinstance(hub_user, dict):
                bound += 1
            items.append({
                "tenantToken": _mask(str(token)),
                "device": str(tenant.get("device") or ""),
                "username": str((hub_user or {}).get("username") or ""),
                "notifyTokenMasked": _mask(notify_token),
                "notifyBound": isinstance(hub_user, dict),
                "houseAccess": bool(access),
                "devicesCount": len((hub_user or {}).get("devices") or []),
                "updatedAt": str(tenant.get("updated_at") or ""),
            })
        items.sort(key=lambda x: (not x["houseAccess"], x["device"]))
        return {
            "ok": True,
            "summary": {"total": len(items), "allowed": allowed,
                        "denied": denied, "notifyBound": bound},
            "users": items,
        }

    def set_house_access(self, token: str, enabled: bool) -> dict[str, Any]:
        if self.meter is None:
            return {"ok": False, "error": "meter_store_unavailable"}
        full = self.meter.resolve_token(str(token or ""))
        if full is None:
            return {"ok": False, "error": "tenant_not_found"}
        tenants = self.meter.store.load_tenants()
        tenant = tenants.get(full) if isinstance(tenants, dict) else None
        if not isinstance(tenant, dict):
            return {"ok": False, "error": "tenant_not_found"}
        notify_token = str(tenant.get("notify_user_token") or "")
        # 按“用户”开关：同一 notify_user_token 下的多台设备/租户一起切换，避免只关一台造成半开半关。
        targets = [t for t, row in tenants.items()
                   if isinstance(row, dict)
                   and notify_token
                   and str(row.get("notify_user_token") or "") == notify_token]
        if not targets:
            targets = [full]
        changed = 0
        for t in targets:
            res = self.meter.store.upsert_config(t, {"house_access": bool(enabled)})
            if res is not None:
                changed += 1
        return {"ok": changed > 0, "tenant": _mask(full),
                "houseAccess": bool(enabled), "changed": changed,
                "error": None if changed else "update_failed"}

    # ---- b42：用户身份（仅用于定向推送分组，不做权限限制）----
    def set_user_role(self, token: str, role: str) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        role = str(role or "").strip()
        if role not in ROLE_KEYS:
            return {"ok": False, "error": "bad_role"}
        token = str(token or "")
        if not token:
            return {"ok": False, "error": "missing_token"}
        found = False
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        with self.hub.store.lock:
            doc = self.hub.store.doc()
            user = doc.get("users", {}).get(token)
            if isinstance(user, dict):
                user["role"] = role
                user["updated_at"] = now
                self.hub.store.save(doc)
                found = True
        # 纯 App 用户没有 notify 档案，身份写进 tenants.json 对应租户。
        tenants = self._tenants()
        changed = 0
        for t, row in tenants.items():
            if not isinstance(row, dict):
                continue
            if str(t) == token or str(row.get("notify_user_token") or "") == token:
                row["role"] = role
                row["updated_at"] = now
                changed += 1
        if changed and self.meter is not None:
            self.meter.store.save_tenants(tenants)
        if not found and not changed:
            return {"ok": False, "error": "unknown_user"}
        return {"ok": True, "userToken": _mask(token), "role": role}

    # ---- b54：用户管理（删除用户并断开全部服务器通道）----
    def delete_user(self, token: str) -> dict[str, Any]:
        """删除 App 用户：移除 notify 档案、用户名索引、该用户名下全部租户令牌。

        删除前把相关令牌的 SHA256 写进 notify.json 的 revoked 墓碑；鉴权命中墓碑时
        回 403 + user_revoked，App 下次联网就能弹出“服务器已断开与你的连接”。
        房源数据不在这里删：用户要求的是断开账号通道，数据归属需要管理员另行决定。
        """
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        token = str(token or "").strip()
        if not token:
            return {"ok": False, "error": "missing_token"}
        user = self.hub.store.get_user(token)
        tenants = self._tenants()
        removed_tokens = [str(t) for t, row in tenants.items()
                          if isinstance(row, dict)
                          and (str(t) == token
                               or str(row.get("notify_user_token") or "") == token)]
        if not isinstance(user, dict) and not removed_tokens:
            return {"ok": False, "error": "unknown_user"}
        username = str((user or {}).get("username") or "")
        if not username:
            for t in removed_tokens:
                row = tenants.get(t) or {}
                username = str(row.get("username") or row.get("name") or "")
                if username:
                    break
        revoked = self.hub.revoke_tokens(list(dict.fromkeys(removed_tokens + [token])),
                                          username=username)
        with self.hub.store.lock:
            doc = self.hub.store.doc()
            doc.get("users", {}).pop(token, None)
            index = doc.get("username_index")
            if isinstance(index, dict):
                for key, value in list(index.items()):
                    if str(value) == token:
                        index.pop(key, None)
            self.hub.store.save(doc)
        if removed_tokens and self.meter is not None:
            for t in removed_tokens:
                tenants.pop(t, None)
            self.meter.store.save_tenants(tenants)
        return {"ok": True, "username": username, "userToken": _mask(token),
                "removedTenants": len(removed_tokens), "revokedTokens": revoked}

    # ---- b42：定向推送 / 服务器备份完成通知 ----
    def backup_notify_settings(self) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.backup_notify_settings()

    def save_backup_notify(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.set_backup_notify_settings(payload)

    def send_backup_notice(self, item: dict[str, Any], test: bool = False) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.send_backup_notice(
            item, test=test,
            tokens_override=self.admin_tokens() if test else None)


    # ---- 企业微信通道（后台集中管理）----
    def wecom_info(self) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        doc = self.hub.store.doc()
        raw = self.hub._admin_push(doc).get("wecom") or {}
        relay = self.hub.wecom_relay_status()
        users: list[dict[str, Any]] = []
        for token, user in (doc.get("users") or {}).items():
            if not isinstance(user, dict):
                continue
            cfg = self.hub._wecom_user_cfg(user)
            users.append({
                "userToken": str(token),
                "tokenMasked": _mask(str(token)),
                "username": str(user.get("username") or ""),
                "role": _role(user),
                "pushEnabled": bool((user.get("prefs") or {}).get("pushEnabled", True) is not False),
                **cfg,
            })
        users.sort(key=lambda x: (not x.get("enabled"), x.get("username") or ""))
        return {
            "ok": True,
            "settings": {
                "enabled": bool(raw.get("enabled")),
                "relayUrl": str(raw.get("relayUrl") or ""),
                "followQrUrl": str(raw.get("followQrUrl") or ""),
                "followQrAvailable": bool(str(raw.get("followQrData") or "").strip()
                                          or str(raw.get("followQrUrl") or "").strip()),
                "followQrUpdatedAt": str(raw.get("followQrUpdatedAt") or ""),
            },
            "relay": relay,
            "users": users,
            "modules": [{"key": k, "name": v} for k, v in (
                ("meter", "电表告警"), ("house", "房源动态"),
                ("todo", "待办提醒"), ("business", "经营提醒"))],
        }

    def save_wecom(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        if not isinstance(payload, dict):
            return {"ok": False, "error": "bad_request"}
        global_in: dict[str, Any] = {}
        for key in ("enabled", "relayUrl", "followQrUrl"):
            if key in payload:
                global_in[key] = payload[key]
        if "followQrData" in payload:
            qr_data = str(payload.get("followQrData") or "")
            if qr_data and not qr_data.startswith("data:image/"):
                return {"ok": False, "error": "bad_qr_image"}
            if len(qr_data) > 3_000_000:
                return {"ok": False, "error": "qr_image_too_large"}
            global_in["followQrData"] = qr_data
            global_in["followQrUpdatedAt"] = (time.strftime("%Y-%m-%d %H:%M:%S")
                                              if qr_data else "")
        if global_in:
            res = self.hub.set_admin_settings({"wecom": global_in})
            if not res.get("ok"):
                return {"ok": False, "error": "save_failed", "detail": res}
        relay_res: dict[str, Any] = {}
        relay_in = payload.get("relay")
        if isinstance(relay_in, dict) and any(str(v or "").strip() for v in relay_in.values()):
            relay_payload = {}
            for key in ("corpid", "agentid", "secret", "touser"):
                if key in relay_in:
                    relay_payload[key] = str(relay_in.get(key) or "").strip()
            relay_res = self.hub.wecom_relay_config(relay_payload)
            if not relay_res.get("ok"):
                return {"ok": False, "error": "relay_config_failed",
                        "message": relay_res.get("error") or relay_res.get("message") or "企微中继配置失败",
                        "relay": relay_res}
        return {"ok": True, "relay": relay_res or self.hub.wecom_relay_status(),
                "info": self.wecom_info()}

    def wecom_qr(self) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.wecom_qr()

    def wecom_test(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        # 后台企微测试也只发管理员；不再支持按 touser 直接指定任意成员。
        return self._admin_test(lambda token: self.hub.test_wecom(token))

    def set_wecom_user(self, token: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.set_wecom(str(token or ""), payload)

    # ---- b62：三通道测试 / 移除 ----
    def channels_status(self) -> dict[str, Any]:
        data = self.overview()
        return {"ok": data.get("ok", False), "channels": data.get("channels", {}),
                "summary": data.get("summary", {}), "users": data.get("users", []),
                "serverTime": data.get("serverTime", "")}

    def test_bark(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self._admin_test(lambda token: self.hub.send_test(token, channels=["bark"]))

    def test_wechat(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self._admin_test(lambda token: self.hub.test_wechat(token))

    def _admin_test(self, sender: Any) -> dict[str, Any]:
        """后台测试只投管理员；返回逐管理员结果，绝不因 payload 里的 userToken 改收件人。"""
        recipients = self.admin_recipients()
        if not recipients:
            return {"ok": False, "error": "no_admin",
                    "message": "推送中心还没有 role=admin 的用户，先把管理员账号角色设为管理员"}
        results = []
        ok_any = False
        for row in recipients:
            try:
                res = sender(row["token"])
            except Exception as exc:
                res = {"ok": False, "error": str(exc)[:200]}
            ok = bool(res.get("ok"))
            ok_any = ok_any or ok
            results.append({"token": _mask(row["token"]), "username": row["username"],
                            "ok": ok, "error": str(res.get("error") or ""),
                            "sent": int(res.get("sent") or 0),
                            "total": int(res.get("total") or 0)})
        return {"ok": ok_any, "sent": sum(1 for r in results if r["ok"]),
                "total": len(results), "recipients": [
                    {"username": r["username"], "tokenMasked": r["token"]} for r in results],
                "results": results}

    def test_template(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        key = str((payload or {}).get("key") or "").strip()
        module = str((payload or {}).get("module") or "").strip()
        event = str((payload or {}).get("event") or "").strip()
        if key and ":" in key:
            module, event = key.split(":", 1)
        if not module or not event:
            return {"ok": False, "error": "bad_template_key"}
        channel = str((payload or {}).get("channel") or "bark").strip().lower()
        if channel not in ("bark", "wechat", "wecom"):
            return {"ok": False, "error": "bad_channel"}
        res = self._admin_test(
            lambda token: self.hub.test_template(token, module, event, channel))
        res["module"] = module
        res["event"] = event
        res["channel"] = channel
        return res

    def remove_bark_device(self, token: str, device_id: str) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        view = self.hub.remove_device(str(token or ""), device_id=str(device_id or ""))
        if view is None:
            return {"ok": False, "error": "unauthorized"}
        return {"ok": True, "user": view}

    def remove_bark_user(self, token: str) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        token = str(token or "")
        view = self.hub.clear_bark_devices(token)
        if view is None:
            # 纯 App 租户没有 notify 档案，本来就没有 Bark 设备可移除。
            # 后台历史页面会把它列进 Bark 通道，这里做成幂等成功，避免“点移除报错”；
            # 不删除租户、不影响房源接入。
            if token in self._tenants():
                return {"ok": True, "removed": 0,
                        "message": "该用户没有绑定 Bark 设备"}
            return {"ok": False, "error": "unauthorized"}
        return {"ok": True, "user": view}

    def remove_wechat_user(self, token: str) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.clear_wechat(str(token or ""))

    def remove_wecom_user(self, token: str) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.clear_wecom_user(str(token or ""))

    # ---- b41：全局事件文案 / Bark 自定义图标 / 指定设备通知 ----
    def settings(self) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.admin_catalog()

    def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.set_admin_settings(payload)

    def send_custom(self, user_token: str, device_ids: Any,
                    title: str, body: str, channels: Any = None) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        if not str(user_token or "").strip():
            return {"ok": False, "error": "user_required"}
        ids = [str(x) for x in device_ids] if isinstance(device_ids, list) else None
        picked = [str(x) for x in channels] if isinstance(channels, list) else None
        if picked is not None and not picked:
            return {"ok": False, "error": "channels_required"}
        res = self.hub.send_admin_custom(str(user_token), ids, title, body, picked)
        return {"ok": bool(res.get("ok")), **res}
