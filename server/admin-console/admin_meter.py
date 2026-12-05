#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公寓管家 · 管理后台 —— 电表值守可视化与控制（admin_meter）
==========================================================
数据源复用现有运行时，不另建库：
- meter-watch Store：tenants.json（账户/开关/设置/电表清单/推送绑定）、state.json（最近一轮读数）、
  service.json（接入码 enroll_code）。
- notify-hub HubRuntime：把租户绑定的 notify_user_token 映射到 App 用户名、设备、模块开关与最近投递状态。

提供：
- 汇总（账户数、值守中/暂停、电表数、推送正常/异常）。
- 逐账户明细：App 用户、设备、阈值、轮询间隔、低电量开关、电表详情、推送状态、最近一轮结果。
- 账户控制：启停值守、改阈值/轮询/低电量开关；改动可由上层按推送范围选择 Bark 通知。
- 接入码展示与轮换；惰性检查满 24 小时自动换新。
- 最新快照导出（JSON 字节 + 文件名）。
"""

from __future__ import annotations

import secrets
import sys
import time
from pathlib import Path
from typing import Any

try:
    from meter_room import room_fields
except ImportError:  # 源码树/单测兜底
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "meter-watch"))
    from meter_room import room_fields

CODE_ROTATE_SEC = 24 * 3600


def _new_enroll_code() -> str:
    """8 位随机数字接入码（允许前导 0，固定 8 位）。"""
    return f"{secrets.randbelow(10 ** 8):08d}"


def _mask_token(t: str) -> str:
    t = str(t or "")
    if len(t) <= 10:
        return "****" if t else ""
    return f"{t[:6]}…{t[-4:]}"


class MeterConsole:
    def __init__(self, store: Any, hub: Any) -> None:
        self.store = store
        self.hub = hub

    # ---- 接入码 ----
    def code_info(self) -> dict[str, Any]:
        svc = self.store.svc
        rotated = float(svc.get("enroll_code_rotated_at") or 0.0)
        self._maybe_rotate(force=False)
        svc = self.store.svc
        rotated = float(svc.get("enroll_code_rotated_at") or 0.0)
        remaining = max(0, int(CODE_ROTATE_SEC - (time.time() - rotated))) if rotated else CODE_ROTATE_SEC
        return {
            "enrollCode": str(svc.get("enroll_code") or ""),
            "rotatedAt": rotated,
            "remainingSec": remaining,
            "rotateIntervalSec": CODE_ROTATE_SEC,
        }

    def rotate_code(self) -> dict[str, Any]:
        self._maybe_rotate(force=True)
        svc = self.store.svc
        return {"ok": True, "enrollCode": str(svc.get("enroll_code") or ""),
                "rotatedAt": float(svc.get("enroll_code_rotated_at") or 0.0)}

    def _maybe_rotate(self, force: bool) -> None:
        svc = self.store.svc
        last = float(svc.get("enroll_code_rotated_at") or 0.0)
        now = time.time()
        if force:
            svc["enroll_code"] = _new_enroll_code()
            svc["enroll_code_rotated_at"] = now
            self.store.save_service(svc)
            return
        if last == 0.0:
            # 首次载入：已有接入码则仅补记轮换时间，不随意换码；无码才生成
            if not svc.get("enroll_code"):
                svc["enroll_code"] = _new_enroll_code()
            svc["enroll_code_rotated_at"] = now
            self.store.save_service(svc)
            return
        if now - last >= CODE_ROTATE_SEC:
            svc["enroll_code"] = _new_enroll_code()
            svc["enroll_code_rotated_at"] = now
            self.store.save_service(svc)

    # ---- 账户视图 ----
    def _hub_user_view(self, notify_token: str) -> dict[str, Any]:
        if self.hub is None or not notify_token:
            return {"bound": False}
        user = self.hub.store.get_user(notify_token)
        if not isinstance(user, dict):
            return {"bound": False, "notifyToken": _mask_token(notify_token)}
        prefs = user.get("prefs") if isinstance(user.get("prefs"), dict) else {}
        modules = prefs.get("modules") if isinstance(prefs.get("modules"), dict) else {}
        devices = user.get("devices") or []
        recent = list(user.get("events", []) or [])[-3:]
        push_enabled = prefs.get("enabled", True) is not False
        meter_enabled = modules.get("meter", True) is not False
        # b75：推送是否正常不能只看 Bark 总开关。Bark 关闭但企业微信/公众号
        # 仍可用时，电表照样能送达；按聚合通道的实际可用状态判定。
        channel_view: dict[str, Any] = {}
        try:
            channel_view = self.hub.channels_status(notify_token)
        except Exception:
            channel_view = {}
        active_channels = [str(x) for x in (channel_view.get("active") or []) if x]
        if channel_view.get("ok"):
            push_ok = meter_enabled and bool(active_channels)
        else:
            push_ok = push_enabled and meter_enabled and len(devices) > 0
        return {
            "bound": True,
            "username": user.get("username", ""),
            "notifyToken": _mask_token(notify_token),
            "pushEnabled": bool(push_enabled),
            "meterModuleEnabled": bool(meter_enabled),
            "devicesCount": len(devices),
            "activeChannels": active_channels,
            "channels": channel_view.get("channels") or [],
            "devices": [{
                "name": d.get("name", ""), "platform": d.get("platform", ""),
                "keyMasked": d.get("keyMasked") if "keyMasked" in d else "",
                "lastOkAt": d.get("last_ok_at", 0), "lastError": d.get("last_error", ""),
            } for d in devices if isinstance(d, dict)],
            "recentEvents": [{
                "at": e.get("at", ""), "title": e.get("title", ""),
                "status": e.get("status", ""), "sent": e.get("sent", 0),
                "total": e.get("total", 0),
            } for e in recent if isinstance(e, dict)],
            "pushOk": bool(push_ok),
        }

    def _meter_rows(self, tenant: dict[str, Any], state_doc: dict[str, Any]) -> list[dict[str, Any]]:
        meters = tenant.get("meters") or []
        mstates = state_doc.get("meters", {}) if isinstance(state_doc.get("meters"), dict) else {}
        rows: list[dict[str, Any]] = []
        for m in meters:
            if not isinstance(m, dict):
                continue
            uid = str(m.get("uid") or "")
            ms = mstates.get(uid, {}) if isinstance(mstates.get(uid), dict) else {}
            shengyu = float(ms.get("shengyu") or 0.0)
            threshold = float((tenant.get("settings") or {}).get("lowThreshold") or 30.0)
            rooms = room_fields(uid, m.get("room") or "")
            last_ok = float(ms.get("last_ok_ts") or 0.0)
            last_read = str(ms.get("shijian") or "")
            if not last_read and last_ok > 0:
                last_read = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last_ok))
            rows.append({
                "uid": uid,
                "room": rooms["room"],
                "roomManual": rooms["roomManual"],
                "roomAuto": rooms["roomAuto"],
                "roomSource": rooms["roomSource"],
                "shengyu": shengyu, "leiji": float(ms.get("leiji") or 0.0),
                "zhuangtai": str(ms.get("zhuangtai") or ""),
                "time": str(ms.get("shijian") or ""),
                "lastReadAt": last_read,
                "lastReadTs": last_ok,
                "lastOkTs": last_ok,
                "low": shengyu <= threshold,
            })
        return rows

    def tenants(self) -> dict[str, Any]:
        tenants = self.store.load_tenants()
        state_doc_all = self.store.load_state_doc().get("tenants", {})
        items: list[dict[str, Any]] = []
        active = paused = meter_total = push_ok = push_bad = 0
        for token, tenant in tenants.items():
            if not isinstance(tenant, dict):
                continue
            enabled = bool(tenant.get("enabled"))
            settings = tenant.get("settings") if isinstance(tenant.get("settings"), dict) else {}
            state_doc = state_doc_all.get(token, {}) if isinstance(state_doc_all, dict) else {}
            rows = self._meter_rows(tenant, state_doc)
            hub_view = self._hub_user_view(str(tenant.get("notify_user_token") or ""))
            if enabled:
                active += 1
            else:
                paused += 1
            meter_total += len(rows)
            if hub_view.get("bound") and hub_view.get("pushOk"):
                push_ok += 1
            elif hub_view.get("bound"):
                push_bad += 1
            items.append({
                "token": _mask_token(token),
                "device": str(tenant.get("device") or ""),
                "enabled": enabled,
                "settings": {
                    "openId": str(settings.get("openId") or ""),
                    "lowThreshold": float(settings.get("lowThreshold") or 30.0),
                    "lowAlertEnabled": bool(settings.get("lowAlertEnabled", True)),
                    "pollIntervalSeconds": int(settings.get("pollIntervalSeconds") or 3600),
                    "pollMode": str(settings.get("pollMode") or "interval"),
                    "fixedPollTime": str(settings.get("fixedPollTime") or "08:00"),
                    "provider": str(settings.get("provider") or "direct"),
                },
                "meters": rows,
                "barkKeysCount": len(tenant.get("bark_keys") or []),
                "hub": hub_view,
                "state": {
                    "lastRoundAt": float(state_doc.get("last_round_at") or 0.0),
                    "lastOkAt": float(state_doc.get("last_ok_at") or 0.0),
                    "consecutiveFailures": int(state_doc.get("consecutive_failures") or 0),
                    "lastError": str(state_doc.get("last_error") or ""),
                },
                "updatedAt": str(tenant.get("updated_at") or ""),
                "createdAt": str(tenant.get("created_at") or ""),
            })
        items.sort(key=lambda x: (not x["enabled"], x["device"]))
        return {
            "ok": True,
            "summary": {
                "tenants": len(items), "active": active, "paused": paused,
                "meters": meter_total, "pushOk": push_ok, "pushBad": push_bad,
            },
            "tenants": items,
        }

    # ---- 控制 ----
    def set_enabled(self, token: str, enabled: bool) -> dict[str, Any]:
        full = self.resolve_token(token)
        if full is None:
            return {"ok": False, "error": "tenant_not_found"}
        res = self.store.upsert_config(full, {"enabled": bool(enabled)})
        return {"ok": res is not None, "enabled": bool((res or {}).get("enabled"))}

    def update_settings(self, token: str, settings: dict[str, Any]) -> dict[str, Any]:
        full = self.resolve_token(token)
        if full is None:
            return {"ok": False, "error": "tenant_not_found"}
        res = self.store.upsert_config(full, {"settings": settings})
        if res is None:
            return {"ok": False, "error": "update_failed"}
        return {"ok": True, "settings": res.get("settings")}

    def set_meter_room(self, token: str, uid: str, room: str) -> dict[str, Any]:
        """后台手动修改某块表的房号备注；空字符串表示恢复自动识别。"""
        full = self.resolve_token(token)
        if full is None:
            return {"ok": False, "error": "tenant_not_found"}
        uid = str(uid or "").strip()
        room = str(room or "").strip()[:100]
        tenant = self.store.load_tenants().get(full)
        if not isinstance(tenant, dict):
            return {"ok": False, "error": "tenant_not_found"}
        meters = tenant.get("meters") if isinstance(tenant.get("meters"), list) else []
        found = False
        cleaned: list[dict[str, Any]] = []
        for m in meters:
            if not isinstance(m, dict):
                continue
            item = dict(m)
            if str(item.get("uid") or "").strip() == uid:
                # 户号误填进房号时按清空处理，展示层会回退到自动识别。
                item["room"] = "" if (room.isdigit() and room == uid) else room
                found = True
            cleaned.append(item)
        if not found:
            return {"ok": False, "error": "meter_not_found"}
        res = self.store.upsert_config(full, {"meters": cleaned})
        if res is None:
            return {"ok": False, "error": "update_failed"}
        rooms = room_fields(uid, room if not (room.isdigit() and room == uid) else "")
        # 同步 state.json，后台弹窗和 App 快照立即可见，不必等下一轮轮询。
        doc = self.store.load_state_doc()
        tstate = (doc.get("tenants") or {}).get(full)
        if isinstance(tstate, dict):
            ms = (tstate.get("meters") or {}).get(uid)
            if isinstance(ms, dict):
                ms["room"] = rooms["room"]
                self.store.save_state_doc(doc)
        return {"ok": True, "uid": uid, **rooms}

    def meter_history(self, token: str, uid: str) -> dict[str, Any]:
        """单块表的服务器刷新记录：t=Unix 秒、s=剩余、l=累计，最多 200 条。

        单独接口按需读，避免 /api/meter/tenants 列表把几十块表 × 200 条历史
        一次性塞进后台首屏；App 的 /api/meter/state 仍整包带 history。
        """
        full = self.resolve_token(token)
        if full is None:
            return {"ok": False, "error": "tenant_not_found"}
        uid = str(uid or "").strip()
        tenant = self.store.load_tenants().get(full) or {}
        doc = self.store.load_state_doc()
        tstate = (doc.get("tenants") or {}).get(full) or {}
        ms = ((tstate.get("meters") or {}).get(uid)
              if isinstance(tstate.get("meters"), dict) else None)
        if not isinstance(ms, dict):
            return {"ok": True, "uid": uid, "room": "", "history": []}
        history: list[dict[str, float]] = []
        for p in (ms.get("history") if isinstance(ms.get("history"), list) else [])[-200:]:
            if not isinstance(p, dict):
                continue
            try:
                history.append({"t": round(float(p.get("t") or 0.0), 3),
                                "s": round(float(p.get("s") or 0.0), 3),
                                "l": round(float(p.get("l") or 0.0), 3)})
            except (TypeError, ValueError):
                continue
        room = ""
        for m in tenant.get("meters") or []:
            if isinstance(m, dict) and str(m.get("uid") or "").strip() == uid:
                room = str(room_fields(uid, m.get("room") or "")["room"] or "")
                break
        return {"ok": True, "uid": uid, "room": room or str(ms.get("room") or ""),
                "history": history, "count": len(history)}

    def delete_tenant(self, token: str) -> dict[str, Any]:
        """从电表值守移除账户：删 tenants.json 里的租户与 state.json 里的对应运行态。

        只动电表值守本身，不删通知中心登录账户、不删房源、不删历史抄表数据库；
        移除后 App 的那台设备需要重新接入才能恢复云端值守。用于清理 PC/Windows
        这类没有电表、却占用值守账户列表的僵尸租户。
        """
        full = self.resolve_token(token)
        if full is None:
            return {"ok": False, "error": "tenant_not_found"}
        tenants = self.store.load_tenants()
        tenant = tenants.pop(full, None)
        if tenant is None:
            return {"ok": False, "error": "tenant_not_found"}
        self.store.save_tenants(tenants)

        doc = self.store.load_state_doc()
        states = doc.get("tenants")
        if isinstance(states, dict):
            states.pop(full, None)
            self.store.save_state_doc(doc)
        return {"ok": True, "removed": True,
                "device": str((tenant or {}).get("device") or ""),
                "username": str((tenant or {}).get("username") or "")}

    def _find_tenant(self, token: str) -> dict[str, Any] | None:
        full = self.resolve_token(token)
        if full is None:
            return None
        return self.store.load_tenants().get(full)

    def resolve_token(self, mask_or_full: str) -> str | None:
        """后台传入的可能是脱敏串（列表接口回传值），也可能是完整 token；两种都能定位。"""
        for existing_token, existing in self.store.load_tenants().items():
            if existing_token == mask_or_full or _mask_token(existing_token) == mask_or_full:
                return existing_token
        return None

    # ---- 快照导出 ----
    def snapshot_export(self) -> tuple[bytes, str]:
        import json
        doc = self.tenants()
        # 导出时附带原始完整 token 不在其中（视图已脱敏）；文件名带时间戳
        stamp = time.strftime("%Y%m%d-%H%M%S")
        filename = f"meter-snapshot-{stamp}.json"
        return json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8"), filename
