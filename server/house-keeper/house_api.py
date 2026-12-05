#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公寓管家 · 房源板块 HTTP 路由（house_api）
=========================================
以鸭子类型挂载到 8082 的 CloudHandler（复用其 _send/_read_json/_require_auth），
不新开端口。结构化数据落 HouseStore(SQLite)，写入成功后立即异步投递 outbox，
经 notify_hub.broadcast 实时推送到所有接入设备（排除发起设备）。

路由（均需 Bearer，health 除外）：
  GET  /api/house/health
  GET  /api/house/stats
  GET  /api/house/houses?since=&includeDeleted=
  GET  /api/house/houses/{roomKey}
  GET  /api/house/houses/{roomKey}/ledger
  POST /api/house/houses                 upsert（body 带 expectedRevision/originDeviceId/operator）
  POST /api/house/houses:batch
  DELETE /api/house/houses/{roomKey}     软删除（移入回收站）
  POST /api/house/houses/{roomKey}/restore
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import urllib.parse
from typing import Any

PREFIX = "/api/house"
PUBLIC_PREFIX = "/api/public"
# 媒体上传上限 500MB（图片 / 视频）
MEDIA_BODY_LIMIT = 500 * 1024 * 1024
# 备份 zip 上传上限 8GB（全量备份含照片视频，整包可能数 GB；按块落盘，不整包进内存）
BACKUP_BODY_LIMIT = 8 * 1024 * 1024 * 1024
# 备份目录归属：当前单库固定 default；阶段 D 可按令牌隔离
BACKUP_OWNER = "default"
# 对外分享域名（微信抓取只用 80/443）。由 systemd 注入，例如 http://114.132.93.85；
# 为空时仍按请求 Host 生成，保持旧行为。
PUBLIC_ORIGIN = (os.environ.get("HOUSE_PUBLIC_ORIGIN") or "").strip().rstrip("/")
# 是否信任反向代理写入的 X-Forwarded-For。默认不信任，避免客户端伪造随机 IP
# 绕过公开接口限流；确认前面有 nginx/反代时在 .env 设 HOUSE_TRUST_PROXY=1。
TRUST_PROXY = (os.environ.get("HOUSE_TRUST_PROXY") or "").strip().lower() in ("1", "true", "yes")


def _q(handler: Any) -> dict[str, str]:
    parsed = urllib.parse.urlparse(handler.path)
    return dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))


def _header_text(value: Any) -> str:
    """还原 HTTP 头里的备份文件名。

    http.server 按 latin-1 解析头部字节；iOS URLSession 可能直接发 UTF-8，
    也可能发百分号编码。这里先按 latin-1 还原字节再按 UTF-8 解码，最后 unquote，
    两种客户端写法都能得到同一份中文文件名。
    """
    text = str(value or "")
    try:
        text = text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return urllib.parse.unquote(text)


def _bearer(handler: Any) -> str:
    h = handler.headers.get("Authorization") or ""
    return h[7:].strip() if h.startswith("Bearer ") else ""


_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[str, list[float]] = {}


def _client_ip(handler: Any) -> str:
    if TRUST_PROXY:
        forwarded = (handler.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if forwarded:
            return forwarded
    return str((getattr(handler, "client_address", None) or ("",))[0])


def _rate_limit(handler: Any, bucket: str, limit: int, window: float = 60.0) -> bool:
    """固定窗口限流；返回 True 表示放行。只用于公开接口，防止被刷。"""
    key = f"{bucket}:{_client_ip(handler)}"
    now = time.monotonic()
    with _RATE_LOCK:
        # 防内存无限增长：桶太多时顺手清掉所有已过窗的 key。
        if len(_RATE_BUCKETS) > 4096:
            for k in [k for k, v in _RATE_BUCKETS.items()
                      if not v or now - v[-1] >= window]:
                _RATE_BUCKETS.pop(k, None)
        items = [t for t in _RATE_BUCKETS.get(key, []) if now - t < window]
        if len(items) >= limit:
            _RATE_BUCKETS[key] = items
            return False
        items.append(now)
        _RATE_BUCKETS[key] = items
    return True


def _ip_hash(handler: Any) -> str:
    import hashlib
    return hashlib.sha256(("gy-share:" + _client_ip(handler)).encode("utf-8")).hexdigest()[:32]


def _share_token(handler: Any, q: dict[str, str] | None = None) -> tuple[str, dict[str, Any] | None]:
    token = str((q or _q(handler)).get("t") or "")
    return token, None


_DELIVER_LOCK = threading.Lock()


def _public_event_data(raw: Any) -> dict[str, Any]:
    """投递事件里不携带内部通知范围字段，避免把目标用户 token 带进事件详情。"""
    data = dict(raw) if isinstance(raw, dict) else {}
    data.pop("notifyScope", None)
    data.pop("notifyUserToken", None)
    return data


def deliver_pending(store: Any, hub: Any) -> None:
    """把待投递 outbox 逐条投递；同一进程同一时刻只允许一个投递者。

    这是单进程部署的单飞锁：后台保存、App 保存、值守 tick 同时触发时，
    不会再有两条线程同时拿到同一条 pending outbox 而重复广播。
    """
    if hub is None:
        return
    if not _DELIVER_LOCK.acquire(blocking=False):
        return
    try:
        for item in store.pending_outbox(limit=50):
            event_key = str(item.get("eventId") or f"outbox-{item['id']}")
            data = item.get("data") if isinstance(item.get("data"), dict) else {}
            scope = str(data.get("notifyScope") or "all").lower()
            public_data = _public_event_data(data)

            if scope == "none":
                store.mark_outbox(item["id"], "skipped")
                continue

            if scope == "self":
                target = str(data.get("notifyUserToken") or "")
                if not target:
                    store.mark_outbox(item["id"], "failed")
                    continue
                res = hub.dispatch(
                    target, "house", item["action"], item["title"], item["body"],
                    data=public_data,
                    idem_key=f"house:{event_key}")
            else:
                # v1.2：房源变更一律广播给所有接入房源板块的用户（含编辑者本人），
                # 不再按 originDeviceId 排除编辑设备；App 成功路径也不再发本地通知，
                # 避免编辑者收不到远程推送或本机/远程只响一边。
                res = hub.broadcast(
                    "house", item["action"], item["title"], item["body"],
                    data=public_data,
                    idem_key=f"house:{event_key}")

            # broadcast 没有目标设备时允许标记 sent（账本已可追溯，不永久堆积），
            # 但 b82 要把“无设备”次数落库，避免静默丢事件查不到。
            if res.get("ok"):
                store.mark_outbox(item["id"], "sent")
            elif scope != "self" and res.get("total", 0) == 0:
                store.mark_outbox(item["id"], "sent")
                try:
                    if hasattr(store, "note_notify_no_device"):
                        store.note_notify_no_device(event_key)
                except Exception:
                    logging.getLogger("house-api").exception("记录无设备事件失败")
                logging.getLogger("house-api").warning(
                    "house outbox %s no receiver (action=%s)", event_key, item.get("action"))
            elif scope == "self" and res.get("reason") in ("unknown_user", "no_device",
                                                            "module_access_denied",
                                                            "user_disabled", "module_disabled"):
                store.mark_outbox(item["id"], "failed")
    except Exception:  # 单条失败不影响其余，下轮兜底继续
        logging.getLogger("house-api").exception("outbox 投递异常")
    finally:
        _DELIVER_LOCK.release()


def _spawn_deliver(store: Any, hub: Any) -> None:
    if hub is None:
        return
    t = threading.Thread(target=deliver_pending, args=(store, hub), daemon=True)
    t.start()


def _ops_alert(store: Any, hub: Any, key: str, title: str, body: str,
               cooldown: int = 3600) -> bool:
    """服务器运维告警：同一 key 冷却期内只推一次，状态落 app_config。"""
    try:
        state = store.config_get("ops_alerts")
    except Exception:
        state = {}
    if not isinstance(state, dict):
        state = {}
    last = float(state.get(key) or 0)
    now = time.time()
    if now - last < cooldown:
        return False
    try:
        res = hub.broadcast("house", "ops_" + key[:20], title, body,
                            data={"alert": key})
        if not isinstance(res, dict) or not res.get("ok"):
            # 没有推送目标/全部设备失败时不写冷却时间，下一轮仍会尝试。
            logging.getLogger("house-api").warning(
                "运维告警未送达 key=%s res=%s", key, res)
            return False
    except Exception:
        logging.getLogger("house-api").exception("运维告警推送失败 key=%s", key)
        return False
    state[key] = now
    try:
        store.config_set("ops_alerts", state)
    except Exception:
        pass
    return True


def ops_tick(store: Any, hub: Any) -> None:
    """worker 每 tick 调用：磁盘余量告警 + 每日服务器库备份。

    * 磁盘：每 6 小时检查一次，剩余 < 2GB 或使用率 > 90% 告警（1 小时冷却）。
    * 备份：每天 03:00 后备份一次 house_v2.db，保留最近 7 份；失败立即告警。
    * 备份与主库同机仅作快速回滚，不解决整机磁盘故障（用户已确认先不管）。
    """
    import datetime as dt
    now = dt.datetime.now()
    state = store.config_get("ops_state")
    if not isinstance(state, dict):
        state = {}
    # 磁盘
    last_disk = float(state.get("lastDiskCheckAt") or 0)
    if time.time() - last_disk > 6 * 3600:
        try:
            # 媒体/数据库/备份实际所在盘：媒体目录优先，其次数据库目录。
            # 以前固定检查 "/"，挂独立数据盘时会误报“磁盘充足”。
            disk_root = getattr(getattr(store, "media", None), "root", None) or store.path.parent
            usage = shutil.disk_usage(str(disk_root))
            free_gb = usage.free / (1024 ** 3)
            percent = usage.used / usage.total * 100 if usage.total else 0
            if usage.free < 2 * 1024 ** 3 or percent > 90:
                _ops_alert(store, hub, "disk_low", "服务器磁盘余量不足",
                           f"{disk_root} 剩余 {free_gb:.1f} GB（已用 {percent:.0f}%），请清理媒体或扩容。",
                           cooldown=3600)
        except OSError:
            pass
        state["lastDiskCheckAt"] = time.time()
    # 每日数据库备份
    today = now.strftime("%Y-%m-%d")
    if state.get("lastBackupDay") != today and now.hour >= 3:
        try:
            dest_dir = store.db_backup_dir
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = dest_dir / f"house_v2-{today}.db"
            tmp = target.with_suffix(".db.part")
            src = sqlite3.connect(str(store.path))
            dst = sqlite3.connect(str(tmp))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            tmp.replace(target)
            state["lastBackupDay"] = today
            state["lastBackupAt"] = time.time()
            state["lastBackupFile"] = str(target)
            # b42：自动备份完成也按后台选定接收人发通知（未启用/未选人不发）。
            try:
                stats: dict[str, Any] = {}
                ro = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
                try:
                    for table in ("houses", "ledger_events", "media_refs"):
                        try:
                            stats[table] = int(ro.execute(
                                f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                        except sqlite3.Error:
                            stats[table] = 0
                finally:
                    ro.close()
                stats["rows"] = sum(int(v) for v in stats.values())
                hub.send_backup_notice({"name": target.name,
                                        "size": target.stat().st_size,
                                        "stats": stats, "auto": True})
            except Exception:
                logging.getLogger("house-api").exception("自动备份通知发送失败")
            # 只保留最近 7 份
            files = sorted(dest_dir.glob("house_v2-*.db"), key=lambda p: p.stat().st_mtime,
                           reverse=True)
            for old in files[7:]:
                try:
                    old.unlink()
                except OSError:
                    pass
        except Exception as exc:
            logging.getLogger("house-api").exception("服务器数据库备份失败")
            _ops_alert(store, hub, "backup_failed", "服务器备份失败",
                       f"house_v2.db 备份失败：{str(exc)[:160]}", cooldown=3600)
    # 历史表保留策略：每天一次，防止 outbox/ops/audit/visit 无限增长。
    if state.get("lastPruneDay") != today:
        try:
            removed = store.prune_history(
                outbox_days=int(os.environ.get("HOUSE_OUTBOX_KEEP_DAYS", "30")),
                ops_days=int(os.environ.get("HOUSE_OPS_KEEP_DAYS", "180")),
                audit_days=int(os.environ.get("HOUSE_AUDIT_KEEP_DAYS", "365")),
                visit_days=int(os.environ.get("HOUSE_VISIT_KEEP_DAYS", "365")),
            )
            state["lastPruneDay"] = today
            state["lastPruneAt"] = time.time()
            state["lastPruneRemoved"] = removed
        except Exception:
            logging.getLogger("house-api").exception("历史表清理失败")
    try:
        store.config_set("ops_state", state)
    except Exception:
        pass


def route_request(handler: Any, method: str, path: str, store: Any, hub: Any) -> bool:
    # b44：短链 /s/<token> 不属于 API 前缀，必须在入口放行，否则会被当成 404 直接拒绝。
    if not (path.startswith(PREFIX) or path.startswith(PUBLIC_PREFIX) or path.startswith("/s/")):
        return False
    method = method.upper()

    def send(code: int, obj: dict[str, Any]) -> bool:
        handler._send(obj, code)
        return True

    def send_file(code: int, data: bytes, content_type: str, download_name: str = "") -> bool:
        handler.send_response(code)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(data)))
        handler.send_header("Cache-Control", "no-store")
        if download_name:
            handler.send_header("Content-Disposition",
                                 f'inline; filename="{download_name}"')
        handler.end_headers()
        try:
            handler.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass
        return True

    def send_path(code: int, path: Any, content_type: str,
                  download_name: str = "") -> bool:
        """流式发送磁盘文件，支持单段 Range。

        iOS Safari / 微信 H5 的 <video> 会先发 Range: bytes=0- 并拖动进度；
        以前整段 read_bytes 再一次性写出，大视频既占内存又无法拖动。
        """
        import os
        try:
            total = os.path.getsize(path)
        except OSError:
            return send(404, {"ok": False, "error": "not_found"})
        start, end = 0, max(0, total - 1)
        status = code
        range_header = (handler.headers.get("Range") or "").strip()
        if range_header.startswith("bytes="):
            spec = range_header[6:].split(",", 1)[0].strip()
            try:
                if spec.startswith("-"):
                    # 后缀范围：最后 N 字节
                    suffix = int(spec[1:] or 0)
                    if suffix <= 0:
                        raise ValueError
                    start = max(0, total - suffix)
                    end = total - 1
                else:
                    a, _, b = spec.partition("-")
                    start = int(a or 0)
                    end = int(b) if b else total - 1
                    if start < 0 or start >= total or end < start:
                        raise ValueError
                    end = min(end, total - 1)
                status = 206
            except (TypeError, ValueError):
                handler.send_response(416)
                handler.send_header("Content-Range", f"bytes */{total}")
                handler.send_header("Content-Length", "0")
                handler.end_headers()
                return True
        length = max(0, end - start + 1)
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(length))
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Cache-Control", "no-store")
        if status == 206:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        if download_name:
            handler.send_header("Content-Disposition",
                                 f'inline; filename="{download_name}"')
        handler.end_headers()
        if getattr(handler, "command", "GET") == "HEAD" or length == 0:
            return True
        try:
            with open(path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    handler.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        return True

    def read_raw(limit: int) -> bytes | None:
        try:
            length = int(handler.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0 or length > limit:
            return None
        return handler.rfile.read(length)

    # 鉴权 + 房源库授权粒度：令牌有效但 house_access=False 的租户仅保留电表通道，
    # 房源相关接口回 403；缺省视为授权，兼容存量租户。公开通道 /api/public/* 不经过这里。
    def auth_house() -> bool:
        auth = handler._require_auth()
        if not auth:
            return False  # _require_auth 已回 401
        token, tenant = auth
        if isinstance(tenant, dict) and tenant.get("house_access") is False:
            send(403, {"ok": False, "error": "forbidden",
                       "detail": "暂无房源访问权限"})
            return False
        # 分享记录/名片/统计按账号隔离。优先用通知账号令牌（同一个人多设备一致），
        # 没有绑定推送账号时退回云端登录令牌；只取 SHA256 前 16 位，不把原始令牌写库。
        identity = ""
        if isinstance(tenant, dict):
            identity = str(tenant.get("notify_user_token") or "").strip()
        identity = identity or str(token or "")
        handler._house_owner = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
        return True

    def owner() -> str:
        return str(getattr(handler, "_house_owner", "") or "")

    def public_record() -> tuple[str, dict[str, Any] | None]:
        """校验签名 + 数据库记录状态；返回 (token, record)。"""
        token = str(_q(handler).get("t") or "")
        payload = store.share_signer.verify(token)
        if not payload:
            return token, None
        rec = store.share_record_by_token(token)
        if not rec or rec.get("revoked"):
            return token, None
        if int(rec.get("expiresAt") or 0) and int(rec["expiresAt"]) < int(time.time()):
            return token, None
        return token, rec

    def public_denied(message: str = "分享链接已失效，请联系房东重新获取。") -> bool:
        import h5_page
        return send_file(410, h5_page.tpl.simple_error("分享链接已失效", message).encode("utf-8"),
                         "text/html; charset=utf-8")

    def room_allowed(rec: dict[str, Any], room_key: str) -> bool:
        kind = rec.get("kind") or "single"
        if kind == "list":
            return True
        if kind == "single":
            return room_key == (rec.get("roomKey") or "")
        return room_key in (rec.get("roomKeys") or [])

    try:
        # ---- 公开只读：签名分享（H5 / 媒体 / 名片 / 埋点）----
        # b44 短链：/s/<token> 等价于旧 /api/public/h5?t=<token>，微信里显示更短；
        # 旧链接继续可用，已经发出的分享不需要换。
        if path.startswith("/s/") and method == "GET":
            token = urllib.parse.unquote(path[3:].strip("/"))
            query = urllib.parse.urlparse(handler.path).query
            handler.path = (f"{PUBLIC_PREFIX}/h5?t={urllib.parse.quote(token)}"
                            + (f"&{query}" if query else ""))
            path = f"{PUBLIC_PREFIX}/h5"

        if path == f"{PUBLIC_PREFIX}/h5" and method == "GET":
            if not _rate_limit(handler, "h5", 120):
                return send(429, {"ok": False, "error": "too_many_requests"})
            import h5_page
            q = _q(handler)
            token, rec = public_record()
            # b45：恢复旧版名片式分享地址 ?roomKey=&n=&p=（不带 token）。
            # 旧地址可能仍被昨天的卡片引用，服务端按房号回查最近一条有效分享记录：
            # 有记录就沿用其 mode/名片并统计访问；没有记录也允许只读脱敏渲染，
            # 保证已经发出去的链接不倒。带 token 的旧短链继续优先。
            legacy_link = False
            if not rec and not str(q.get("t") or "").strip():
                legacy_key = str(q.get("roomKey") or "").strip()
                if not legacy_key:
                    return public_denied()
                latest = store.share_record_latest_by_room(legacy_key)
                if not latest:
                    # 没有分享记录的房号不渲染：避免有人拿房号穷举整栋楼。
                    # 从 App 正常分享过的房源一定会留下记录。
                    return public_denied("这条分享链接已失效，请让房东在 App 里重新分享。")
                if latest.get("revoked") or (int(latest.get("expiresAt") or 0)
                                             and int(latest["expiresAt"]) < int(time.time())):
                    # 撤销/过期后，旧名片链接也一并失效，避免绕过撤销。
                    return public_denied()
                rec = dict(latest or {})
                token = str(rec.get("token") or "")
                rec["kind"] = "single"
                rec["roomKey"] = legacy_key
                rec["mode"] = "masked" if not rec.get("mode") else rec["mode"]
                rec["name"] = str(rec.get("name") or q.get("n") or "")
                rec["phone"] = str(rec.get("phone") or q.get("p") or "")
                legacy_link = True
                if rec.get("id"):
                    # 旧地址没有 t 参数，访问统计直接在这里记一条。
                    store.share_visit_add(
                        share_id=int(rec.get("id") or 0), room_key=legacy_key,
                        mode=str(rec.get("mode") or "masked"),
                        ref=str(q.get("ref") or ""),
                        visitor="", ip_hash=_ip_hash(handler),
                        ua=str(handler.headers.get("User-Agent") or ""))
            wm = None
            try:
                import json as _json
                raw_wm = q.get("wm") or ""
                if raw_wm:
                    wm = _json.loads(raw_wm)
            except Exception:
                wm = None
            if not rec:
                return public_denied()
            kind = rec.get("kind") or "single"
            mode = "full" if rec.get("mode") == "full" else "masked"
            if kind == "list":
                room_key = str(q.get("roomKey") or "").strip()
                page = (h5_page.render_single(store, handler, token, room_key, "masked", wm,
                                        int(rec.get("id") or 0), str(rec.get("owner") or ""),
                                        str(rec.get("name") or ""), str(rec.get("phone") or ""))
                        if room_key else h5_page.render_list(store, handler, token, "masked", wm,
                                                             int(rec.get("id") or 0),
                                                             str(rec.get("owner") or ""),
                                                             str(rec.get("name") or ""),
                                                             str(rec.get("phone") or "")))
            elif kind == "collection":
                page = h5_page.render_collection(store, handler, token, rec.get("roomKeys") or [], mode, wm,
                                               int(rec.get("id") or 0), str(rec.get("owner") or ""),
                                               str(rec.get("name") or ""), str(rec.get("phone") or ""))
            else:
                # b45：旧名片地址要把 og:url 写成当前这条带 roomKey 的地址，
                # 否则微信会把已分享的链接又指回 /s/<token>。
                override = ""
                if legacy_link:
                    override = f"{h5_page._origin(handler)}{handler.path}"
                page = h5_page.render_single(store, handler, token, rec.get("roomKey") or "", mode, wm,
                                          int(rec.get("id") or 0), str(rec.get("owner") or ""),
                                          str(rec.get("name") or ""), str(rec.get("phone") or ""),
                                          share_url_override=override)
            body = page.encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Cache-Control", "no-store, max-age=0")
            handler.end_headers()
            try:
                handler.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return True

        if path == f"{PUBLIC_PREFIX}/rooms" and method == "GET":
            if not _rate_limit(handler, "rooms", 120):
                return send(429, {"ok": False, "error": "too_many_requests"})
            token, rec = public_record()
            if not rec:
                return send(410, {"ok": False, "error": "link_expired"})
            mode = "full" if rec.get("mode") == "full" else "masked"
            docs = store.public_rooms(mode=mode)
            # 单房/合集链接只能看到本次分享允许的房号，禁止拿一条单房链接枚举全部房源。
            if str(rec.get("kind") or "single") != "list":
                allowed = set(str(k) for k in (rec.get("roomKeys") or []) if str(k))
                if rec.get("roomKey"):
                    allowed.add(str(rec["roomKey"]))
                docs = [d for d in docs if str(d.get("roomKey") or "") in allowed]
            return send(200, {"ok": True, "mode": mode, "rooms": docs})

        if path.startswith(f"{PUBLIC_PREFIX}/rooms/") and method == "GET":
            if not _rate_limit(handler, "single", 180):
                return send(429, {"ok": False, "error": "too_many_requests"})
            key = urllib.parse.unquote(path[len(f"{PUBLIC_PREFIX}/rooms/"):].strip("/"))
            token, rec = public_record()
            if not rec or not room_allowed(rec, key):
                return send(410, {"ok": False, "error": "link_expired"})
            mode = "full" if rec.get("mode") == "full" else "masked"
            doc = store.public_single(key, mode=mode)
            return send(200 if doc else 404, doc or {"ok": False, "error": "not_found"})

        # b29：公开在线更新块。检查更新只依赖这份非敏感信息，不再受房屋库授权 token 影响。
        if path == f"{PUBLIC_PREFIX}/app-update" and method == "GET":
            app_cfg = store.config_get("app")
            keys = ("update", "changelog", "minimumVersion")
            public_cfg = {k: app_cfg[k] for k in keys if k in app_cfg}
            return send(200, {"ok": True, **public_cfg})

        if path == f"{PUBLIC_PREFIX}/profile" and method == "GET":
            token, rec = public_record()
            if not rec:
                return send(410, {"ok": False, "error": "link_expired"})
            prof = store.profile_get(str(rec.get("owner") or ""))
            return send(200, {"ok": True, "profile": {
                "name": rec.get("name") or prof.get("name", ""),
                "phone": rec.get("phone") or prof.get("phone", ""),
                "qrPath": prof.get("qrPath", "")}})

        if path == f"{PUBLIC_PREFIX}/track" and method == "GET":
            if not _rate_limit(handler, "track", 180):
                return send(429, {"ok": False, "error": "too_many_requests"})
            token, rec = public_record()
            if rec:
                q = _q(handler)
                room = str(q.get("room") or "")[:120]
                if not room:
                    # 脱敏页不在 URL 里带房号；单房分享由服务端回填，合集/列表记聚合值。
                    kind = rec.get("kind") or "single"
                    room = (str(rec.get("roomKey") or "") if kind == "single"
                            else ("collection" if kind == "collection" else "rooms"))
                mode = str(q.get("mode") or rec.get("mode") or "")[:20]
                store.share_visit_add(
                    share_id=int(rec.get("id") or 0), room_key=room, mode=mode,
                    ref=str(q.get("ref") or ""), visitor=str(q.get("visitor") or ""),
                    ip_hash=_ip_hash(handler), ua=str(handler.headers.get("User-Agent") or ""))
            gif = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04"
                   b"\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")
            handler.send_response(200)
            handler.send_header("Content-Type", "image/gif")
            handler.send_header("Content-Length", str(len(gif)))
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            try:
                handler.wfile.write(gif)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return True

        if path.startswith(f"{PUBLIC_PREFIX}/media/") and method == "GET":
            # 兼容旧版客户端：b31 之前安装包 objectKey 走 /api/public/media/releases/xxx，
            # 当时没有独立 release 路由，旧版会拿到 410 错误页并误判“安装包校验失败”。
            # 这里把该前缀重写到公开 release 路由，旧包也能正常在线更新。
            if path.startswith(f"{PUBLIC_PREFIX}/media/releases/"):
                path = f"{PUBLIC_PREFIX}/release/" + path[len(f"{PUBLIC_PREFIX}/media/releases/"):]
            else:
                if not _rate_limit(handler, "media", 900):
                    return send(429, {"ok": False, "error": "too_many_requests"})
                rel = urllib.parse.unquote(path[len(f"{PUBLIC_PREFIX}/media/"):])
                token, rec = public_record()
                if not rec:
                    return send(410, {"ok": False, "error": "link_expired"})
                segs = [s for s in rel.replace("\\", "/").split("/") if s]
                if segs[:1] == ["a"] and len(segs) == 2:
                    # 脱敏分享的不透明媒体别名：只按当前分享记录解析，URL 无房号。
                    rel = store.resolve_share_asset(int(rec.get("id") or 0), segs[1])
                    if not rel:
                        return send(404, {"ok": False, "error": "not_found"})
                    segs = [s for s in rel.replace("\\", "/").split("/") if s]
                if segs[:1] in (["houses"], ["share"]) and len(segs) >= 3:
                    raw_room = segs[1]
                    if raw_room.startswith("~"):
                        # 脱敏页媒体别名：只在当前分享允许的房号里反查，别名本身不可逆。
                        if (rec.get("kind") or "single") == "list":
                            candidates = [str(h.get("roomKey") or "") for h in store.public_rooms("masked")]
                        else:
                            candidates = [str(rec.get("roomKey") or "")] + [str(k) for k in (rec.get("roomKeys") or [])]
                        resolved = store.share_signer.match_room_alias(raw_room, candidates)
                        if not resolved:
                            return send(403, {"ok": False, "error": "forbidden"})
                        segs[1] = resolved
                        rel = "/".join(segs)
                    if not room_allowed(rec, segs[1]):
                        return send(403, {"ok": False, "error": "forbidden"})
                elif segs[:1] == ["profile"]:
                    pass
                else:
                    return send(403, {"ok": False, "error": "forbidden"})
                path_file = store.media.path_rel(rel)
                if path_file is None:
                    return send(404, {"ok": False, "error": "not_found"})
                return send_path(200, path_file, store.media.guess_content_type(rel))

        # b68：保存前轻量测速。只收发 1–64KB，不落库、不写文件。
        # GET 返回 base64 随机字节（下行），POST 读取原始字节（上行）。
        if path == f"{PREFIX}/speedtest" and method in ("GET", "POST"):
            if not auth_house():
                return True
            q = _q(handler)
            try:
                want = int(q.get("bytes") or 24576)
            except ValueError:
                want = 24576
            want = max(1024, min(65536, want))
            if method == "GET":
                payload = os.urandom(want)
                return send(200, {"ok": True, "bytes": len(payload),
                                  "data": base64.b64encode(payload).decode("ascii")})
            try:
                length = int(handler.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0 or length > 65536:
                return send(413, {"ok": False, "error": "bad_size"})
            body = handler.rfile.read(length)
            return send(200, {"ok": True, "bytes": len(body)})

        if path == f"{PREFIX}/health" and method == "GET":
            return send(200, {"ok": True, "service": "house-keeper", **store.stats()})

        # b29：设置页服务器磁盘用量（鉴权后返回；后台看板早就有同一口径）
        if path == f"{PREFIX}/audit" and method == "GET":
            if not auth_house():
                return True
            q = _q(handler)
            try:
                limit = int(q.get("limit") or 100)
            except ValueError:
                limit = 100
            return send(200, {"ok": True,
                              "logs": store.audit_log(q.get("roomKey") or "", limit)})

        if path == f"{PREFIX}/storage" and method == "GET":
            if not auth_house():
                return True
            return send(200, {"ok": True, **store.storage_stats()})

        if path == f"{PREFIX}/stats" and method == "GET":
            if not auth_house():
                return True
            return send(200, {"ok": True, **store.stats()})

        # ---- 名片（姓名 / 电话；二维码图片落服务器）----
        if path == f"{PREFIX}/profile" and method == "GET":
            if not auth_house():
                return True
            return send(200, {"ok": True, "profile": store.profile_get(owner())})

        if path == f"{PREFIX}/profile" and method == "PUT":
            if not auth_house():
                return True
            body = handler._read_json()
            if body is None:
                return send(400, {"ok": False, "error": "bad_json"})
            prof = store.profile_set(
                name=str(body.get("name") or body.get("profile", {}).get("name") or ""),
                phone=str(body.get("phone") or body.get("profile", {}).get("phone") or ""),
                qr_path=str(body.get("qrPath") or ""),
                owner=owner())
            return send(200, {"ok": True, "profile": prof})

        if path == f"{PREFIX}/profile/qrcode" and method == "POST":
            if not auth_house():
                return True
            raw = read_raw(8 * 1024 * 1024)
            if raw is None:
                return send(400, {"ok": False, "error": "bad_or_too_large"})
            file_name = urllib.parse.unquote(handler.headers.get("X-File-Name") or "qrcode.jpg")
            try:
                rel = store.media.save_qrcode(file_name, raw, owner())
            except ValueError as e:
                return send(400, {"ok": False, "error": str(e)})
            current = store.profile_get(owner())
            prof = store.profile_set(
                name=current.get("name", ""), phone=current.get("phone", ""),
                qr_path=rel, owner=owner())
            return send(200, {"ok": True, "qrPath": rel, "profile": prof})

        # ---- 分享资源（400px 封面 / 视频首帧），客户端生成后上传 ----
        if path == f"{PREFIX}/share-asset" and method == "POST":
            if not auth_house():
                return True
            q = _q(handler)
            room_key = str(q.get("roomKey") or "")
            file_name = urllib.parse.unquote(str(q.get("filename") or ""))
            if not room_key or not file_name:
                return send(400, {"ok": False, "error": "roomKey_filename_required"})
            raw = read_raw(12 * 1024 * 1024)
            if raw is None:
                return send(400, {"ok": False, "error": "bad_or_too_large"})
            try:
                rel = store.media.save_share_asset(room_key, file_name, raw)
            except ValueError as e:
                return send(400, {"ok": False, "error": str(e)})
            return send(200, {"ok": True, "objectKey": rel})

        # ---- 在线更新安装包（上传后自动算大小/SHA256）----
        if path == f"{PREFIX}/release" and method == "POST":
            if not auth_house():
                return True
            file_name = urllib.parse.unquote(handler.headers.get("X-File-Name") or "app.ipa")
            raw = read_raw(300 * 1024 * 1024)
            if raw is None:
                return send(400, {"ok": False, "error": "bad_or_too_large"})
            safe = store.media.save_release(file_name, raw)
            return send(200, {"ok": True, "fileName": safe,
                              "size": len(raw),
                              "sha256": hashlib.sha256(raw).hexdigest(),
                              "url": f"{PUBLIC_PREFIX}/release/{urllib.parse.quote(safe)}"})

        if path.startswith(f"{PUBLIC_PREFIX}/release/") and method == "GET":
            name = urllib.parse.unquote(path[len(f"{PUBLIC_PREFIX}/release/"):])
            data = store.media.read_release(name)
            if data is None:
                return send(404, {"ok": False, "error": "not_found"})
            handler.send_response(200)
            handler.send_header("Content-Type", "application/octet-stream")
            handler.send_header("Content-Length", str(len(data)))
            # b32：文件名可能含中文；http.server 的 header 只接受 latin-1，直接用中文会抛 UnicodeEncodeError。
            # 同时给 ASCII 兜底名和 RFC 5987 的 filename*，浏览器/下载器优先用 UTF-8 原名。
            ascii_name = name.encode("ascii", "ignore").decode("ascii").strip()
            # 纯中文文件名按 ASCII 过滤后只剩 ".ipa"（扩展名本身含字母，不能直接判整串），
            # 去掉扩展名后若没有字母数字，兜底名补成 app.ipa，避免下载器看到隐藏文件式名字。
            ext = os.path.splitext(name)[1] or ".ipa"
            stem_ascii = ascii_name[:-len(ext)] if ext and ascii_name.lower().endswith(ext.lower()) else ascii_name
            if not any(ch.isalnum() for ch in stem_ascii):
                ascii_name = "app" + ext
            quoted_name = urllib.parse.quote(name, safe="")
            handler.send_header(
                "Content-Disposition",
                f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quoted_name}")
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            try:
                handler.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return True

        # ---- 分享创建 / 记录 / 获客统计 ----
        if path == f"{PREFIX}/share/create" and method == "POST":
            if not auth_house():
                return True
            body = handler._read_json()
            if not isinstance(body, dict):
                return send(400, {"ok": False, "error": "bad_json"})
            kind = str(body.get("kind") or "single")
            if kind not in ("single", "collection", "list"):
                return send(400, {"ok": False, "error": "bad_kind"})
            mode = "full" if str(body.get("mode") or "masked") == "full" else "masked"
            keys = [str(x) for x in (body.get("roomKeys") or []) if str(x)]
            if kind == "single" and not keys:
                keys = [str(body.get("roomKey") or "")]
            keys = [k for k in keys if k]
            if kind in ("single", "collection") and not keys:
                return send(400, {"ok": False, "error": "room_keys_required"})
            days = int(body.get("expiryDays") or (2 if kind == "list" else 3650))
            profile = store.profile_get(owner())
            name = str(body.get("name") or profile.get("name") or "")
            phone = str(body.get("phone") or profile.get("phone") or "")
            summary = str(body.get("summary") or "")
            if not summary:
                if kind == "single":
                    summary = f"单房分享 · {keys[0]}"
                elif kind == "collection":
                    summary = f"合集分享 · {len(keys)}套"
                else:
                    summary = "公开选房页"
            rec = store.share_records_add(
                room_key=keys[0] if len(keys) == 1 else "",
                channel=str(body.get("channel") or "链接"),
                summary=summary,
                operator=str(body.get("operator") or "App"),
                kind=kind, mode=mode, room_keys=keys,
                name=name, phone=phone, revoke_list=(kind == "list"), owner=owner())
            exp = store.share_signer.expires(days)
            token = store.share_signer.sign(int(rec["id"]), exp)
            # 分享域名只认服务端配置（PUBLIC_ORIGIN）或本次请求 Host；
            # 不再接受客户端 X-Public-Origin，避免已鉴权客户端写进任意域名。
            origin = PUBLIC_ORIGIN
            if not origin:
                proto = (handler.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip()
                host = handler.headers.get("Host") or ""
                origin = f"{proto}://{host}".rstrip("/")
            # b45：单房分享恢复成旧版名片式地址 ?roomKey=&n=&p=
            # 微信抓取时显示的是页面标题/图片，不再是一长串 /api/public/h5?t=...；
            # 合集/选房页仍用 /s/<token>，因为一个链接要带多套房，塞不进 roomKey。
            wm = body.get("watermark")
            if kind == "single":
                url = (f"{origin}/api/public/h5?roomKey={urllib.parse.quote(keys[0])}"
                       f"&n={urllib.parse.quote(name)}&p={urllib.parse.quote(phone)}"
                       f"&v={int(time.time())}")
            else:
                url = f"{origin}/s/{urllib.parse.quote(token)}?v={int(time.time())}"
            if isinstance(wm, dict) and wm:
                import json as _json
                url += "&wm=" + urllib.parse.quote(_json.dumps(wm, ensure_ascii=False))
            rec = store.share_record_finalize(int(rec["id"]), token, url, exp)
            return send(200, {"ok": True, "share": rec, "url": url})

        if path == f"{PREFIX}/share-records" and method == "GET":
            if not auth_house():
                return True
            q = _q(handler)
            try:
                limit = int(q.get("limit") or 200)
            except ValueError:
                limit = 200
            return send(200, {"ok": True, "records": store.share_records_list(limit, owner())})

        if path == f"{PREFIX}/share-records" and method == "POST":
            if not auth_house():
                return True
            body = handler._read_json() or {}
            rec = store.share_records_add(
                room_key=str(body.get("roomKey") or ""),
                channel=str(body.get("channel") or ""),
                summary=str(body.get("summary") or ""),
                operator=str(body.get("operator") or "未知用户"), owner=owner())
            return send(200, {"ok": True, "record": rec})

        if path == f"{PREFIX}/share-stats" and method == "GET":
            if not auth_house():
                return True
            q = _q(handler)
            try:
                days = int(q.get("days") or 30)
            except ValueError:
                days = 30
            return send(200, {"ok": True, **store.share_stats(days, owner())})

        # ---- 远程配置 / 在线更新块（服务器权威，本地可改后回写）----
        if path == f"{PREFIX}/config" and method == "GET":
            if not auth_house():
                return True
            return send(200, {"ok": True, "config": store.config_get("app")})

        if path == f"{PREFIX}/config" and method == "PUT":
            if not auth_house():
                return True
            body = handler._read_json()
            if body is None:
                return send(400, {"ok": False, "error": "bad_json"})
            store.config_set("app", body if isinstance(body, dict) else {})
            return send(200, {"ok": True, "config": store.config_get("app")})

        # ---- 操作日志（云端日志区，服务器权威；App 与后台共用）----
        if path == f"{PREFIX}/ops":
            if not auth_house():
                return True
            if method == "GET":
                q = _q(handler)
                try:
                    limit = int(q.get("limit") or 200)
                except ValueError:
                    limit = 200
                return send(200, {"ok": True, "records": store.list_ops(limit)})
            if method == "POST":
                body = handler._read_json()
                if not isinstance(body, dict):
                    return send(400, {"ok": False, "error": "bad_json"})
                res = store.append_op(
                    category=str(body.get("category") or ""),
                    action=str(body.get("action") or ""),
                    result=str(body.get("result") or ""),
                    detail=str(body.get("detail") or ""),
                    room=str(body.get("room") or ""),
                    operator=str(body.get("operator") or body.get("user") or ""))
                return send(200, res)
            if method == "DELETE":
                q = _q(handler)
                store.delete_op(
                    op_id=q.get("id") or "", t=q.get("t") or "",
                    op=q.get("op") or "", room=q.get("room") or "",
                    user=q.get("user") or "", detail=q.get("detail") or "")
                return send(200, {"ok": True})
            return send(405, {"ok": False, "error": "method_not_allowed"})

        # ---- 孤儿媒体（设置页「清理服务器孤儿媒体」；只扫 media_v2/houses）----
        if path == f"{PREFIX}/media-orphans" and method == "GET":
            if not auth_house():
                return True
            q = _q(handler)
            try:
                min_age = int(q.get("minAge") or 3600)
            except ValueError:
                min_age = 3600
            return send(200, {"ok": True, **store.list_orphan_media(min_age)})

        if path == f"{PREFIX}/media-orphans" and method == "DELETE":
            if not auth_house():
                return True
            body = handler._read_json()
            if not isinstance(body, dict):
                return send(400, {"ok": False, "error": "bad_json"})
            try:
                min_age = int(body.get("minAge") or 3600)
            except (TypeError, ValueError):
                min_age = 3600
            keys = body.get("objectKeys") or []
            if not isinstance(keys, list):
                return send(400, {"ok": False, "error": "objectKeys must be array"})
            return send(200, store.delete_orphan_media(keys, min_age))

        # ---- 房源媒体（服务器磁盘；二进制直传/直出）----
        if path.startswith(f"{PREFIX}/media/"):
            if not auth_house():
                return True
            rest = urllib.parse.unquote(path[len(f"{PREFIX}/media/"):])
            segs = [s for s in rest.strip("/").split("/") if s]
            if len(segs) == 1 and method == "POST":
                room_key = segs[0]
                # 客户端把中文文件名百分号编码后放进 HTTP 头（HTTP 头只能是 ASCII），
                # 这里必须还原，否则中文房号会被截成 "1-1234" 这类 ASCII 前缀，落盘名与账本对不上。
                raw_file_name = (handler.headers.get("X-File-Name")
                                 or _q(handler).get("filename", ""))
                file_name = urllib.parse.unquote(raw_file_name or "")
                kind = handler.headers.get("X-Kind") or ("video" if file_name.lower().endswith((".mov", ".mp4", ".m4v")) else "image")
                try:
                    length = int(handler.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    length = 0
                # 诊断日志：只记录文件名/类型/长度/传输头，不记录令牌和请求体
                print(
                    f"[media] upload room={room_key!r} file={file_name!r} kind={kind!r} "
                    f"length={length} te={handler.headers.get('Transfer-Encoding')!r} "
                    f"ct={handler.headers.get('Content-Type')!r} "
                    f"ua={handler.headers.get('User-Agent')!r}",
                    flush=True,
                )
                if length <= 0 or length > MEDIA_BODY_LIMIT:
                    print(f"[media] reject length={length} limit={MEDIA_BODY_LIMIT} file={file_name!r} path={handler.path}", flush=True)
                    # 请求体未消费就回 400：必须关闭 keep-alive，否则剩余二进制会被当成下一个请求行解析
                    handler.close_connection = True
                    return send(400, {"ok": False, "error": "bad_or_too_large", "length": length, "limit": MEDIA_BODY_LIMIT})
                if not file_name or not store.media.safe_file_name(file_name):
                    file_name = store.media.new_file_name(room_key, "mp4" if kind == "video" else "jpg")
                # 同名/无后缀先唯一化：返回给客户端的 fileName 与实际落盘名必须一致，
                # 不能出现“第一张被后一张同名文件覆盖、账本却仍指旧名”的静默丢图。
                file_name = store.media.unique_house_file_name(room_key, file_name, kind=kind)
                sha_header = (handler.headers.get("X-Content-SHA256") or "").strip().lower()
                if sha_header and len(sha_header) != 64:
                    handler.close_connection = True
                    return send(400, {"ok": False, "error": "bad_sha256"})
                try:
                    # 文件名后缀白名单只用于常规落盘；HTTP 上传入口放宽未知后缀，
                    # 避免历史/跨端文件名（.heif/.avi/编码差异）让整次媒体上传 400。
                    # SHA-256 用于同房源幂等/去重；客户端重试不会产生第二份实体。
                    saved = store.save_media_upload(
                        room_key, file_name, handler.rfile, length,
                        kind=kind, sha256=sha_header, allow_unknown_ext=True,
                        expected_house_uid=(handler.headers.get("X-House-UID") or ""))
                except ValueError as e:
                    print(f"[media] fail room={room_key!r} file={file_name!r} kind={kind!r} length={length} error={e!r}", flush=True)
                    # 出错时请求体可能仍未读完，关闭连接，避免 Bad request version 噪声
                    handler.close_connection = True
                    return send(400, {"ok": False, "error": str(e)})
                return send(200, {"ok": True, "objectKey": saved["objectKey"],
                                  "fileName": store.media.safe_file_name(str(saved["fileName"])),
                                  "kind": kind, "sha256": saved.get("sha256", ""),
                                  "deduplicated": bool(saved.get("deduplicated"))})
            if len(segs) == 2 and method == "GET":
                room_key, file_name = segs[0], segs[1]
                media_path = store.media.house_media_path(room_key, file_name)
                if media_path is None:
                    return send(404, {"ok": False, "error": "not_found"})
                return send_path(
                    200, media_path,
                    store.media.guess_content_type(rel_path=store.media.rel_house(room_key, file_name)))
            if len(segs) == 1 and method == "DELETE":
                # 一次动作批量删除：所有文件只推一次 revision、一条账本、一条通知。
                room_key = segs[0]
                body = handler._read_json() or {}
                files = body.get("files") or []
                if not isinstance(files, list) or not files:
                    return send(400, {"ok": False, "error": "files_required"})
                try:
                    result = store.delete_media_refs_and_files(
                        room_key, [str(f) for f in files],
                        house_uid=str(body.get("houseUid") or ""),
                        expected_revision=(int(body["expectedRevision"])
                                           if isinstance(body.get("expectedRevision"), int) else None),
                        operator=str(body.get("operator") or "未知用户"),
                        origin_device_id=str(body.get("originDeviceId") or ""),
                        action_id=str(body.get("actionId") or ""))
                except Exception as e:
                    if "StaleHouse" in type(e).__name__:
                        return send(409, {"ok": False, "error": "stale_house",
                                          "detail": "房源已被重新收录，旧媒体删除请求已拒绝",
                                          "house": getattr(e, "existing", None) or None})
                    raise
                return send(200, result)
            if len(segs) == 2 and method == "DELETE":
                room_key, file_name = segs[0], segs[1]
                # 先删 DB 引用/哈希，再删磁盘文件；中间失败也不会留下“账本指向已删文件”。
                body = handler._read_json() or {}
                try:
                    store.delete_media_ref_and_file(
                        room_key, file_name,
                        house_uid=str(body.get("houseUid") or ""),
                        expected_revision=(int(body["expectedRevision"])
                                           if isinstance(body.get("expectedRevision"), int) else None),
                        operator=str(body.get("operator") or "未知用户"),
                        origin_device_id=str(body.get("originDeviceId") or ""),
                        action_id=str(body.get("actionId") or ""))
                except Exception as e:
                    if "StaleHouse" in type(e).__name__:
                        return send(409, {"ok": False, "error": "stale_house",
                                          "detail": "房源已被重新收录，旧媒体删除请求已拒绝",
                                          "house": getattr(e, "existing", None) or None})
                    raise
                current = store.get_house(room_key, with_media=False)
                return send(200, {"ok": True, "deleted": file_name,
                                  "revision": int(current["revision"]) if current else None})
            return send(405, {"ok": False, "error": "method_not_allowed"})

        # ---- 备份 zip（服务器磁盘；替代旧 COS backups/ 目录）----
        if path == f"{PREFIX}/backups" and method == "GET":
            if not auth_house():
                return True
            return send(200, {"ok": True,
                              "backups": store.backups.list_backups(BACKUP_OWNER)})

        if path == f"{PREFIX}/backups" and method == "POST":
            if not auth_house():
                return True
            file_name = _header_text(handler.headers.get("X-Backup-Name")) or _q(handler).get("name", "")
            is_auto = (handler.headers.get("X-Is-Auto") or "").lower() in ("1", "true", "yes")
            try:
                length = int(handler.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                length = 0
            if length <= 0 or length > BACKUP_BODY_LIMIT:
                handler.close_connection = True
                return send(400, {"ok": False, "error": "bad_or_too_large",
                                  "length": length, "limit": BACKUP_BODY_LIMIT})
            if not file_name:
                file_name = f"backup-{int(time.time())}.zip"
            try:
                # 大文件按块直接落盘，不能 read_raw 整包读进内存（全量备份含照片视频）
                record = store.backups.save_stream(
                    BACKUP_OWNER, file_name, handler.rfile, length, is_auto)
            except ValueError as e:
                handler.close_connection = True
                return send(400, {"ok": False, "error": str(e)})
            return send(200, {"ok": True, "record": record})

        if path.startswith(f"{PREFIX}/backups/"):
            if not auth_house():
                return True
            rest = urllib.parse.unquote(path[len(f"{PREFIX}/backups/"):])
            segs = [s for s in rest.strip("/").split("/") if s]
            if len(segs) != 1:
                return send(404, {"ok": False, "error": "not_found"})
            name = segs[0]
            if method == "GET":
                path = store.backups.public_path(BACKUP_OWNER, name)
                if path is None:
                    return send(404, {"ok": False, "error": "not_found"})
                # 流式发送，避免大备份整包读入内存
                return send_path(200, path, "application/zip", download_name=name)
            if method == "DELETE":
                deleted = store.backups.delete(BACKUP_OWNER, name)
                if not deleted:
                    return send(404, {"ok": False, "error": "not_found"})
                return send(200, {"ok": True, "deleted": name})
            return send(405, {"ok": False, "error": "method_not_allowed"})


        # ---- b42：房源变更 SSE 长连接（60 秒心跳；客户端另有 60 秒轮询兜底）----
        if path == f"{PREFIX}/events" and method == "GET":
            if not auth_house():
                return True
            q = _q(handler)
            try:
                since = int(q.get("since") or 0)
            except ValueError:
                since = 0
            # 注意：不能走 handler._send（它会写 Content-Length 并结束响应），
            # 这里直接写裸 HTTP 响应，保持连接直到客户端断开。
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
            handler.send_header("Cache-Control", "no-cache, no-transform")
            # 不写 Content-Length：用 Connection: close 明确“正文直到连接关闭”，
            # 服务端保持连接不关，客户端就能持续收到 houses 事件与 60 秒心跳。
            handler.send_header("Connection", "close")
            handler.send_header("X-Accel-Buffering", "no")
            handler.end_headers()

            def _sse(event: str, payload: dict[str, Any]) -> None:
                data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                handler.wfile.write(f"event: {event}\ndata: {data}\n\n".encode("utf-8"))
                handler.wfile.flush()

            last_top = store.top_revision()
            last_heartbeat = time.monotonic()
            try:
                _sse("hello", {"topRevision": last_top, "heartbeat": 60})
                if last_top > since:
                    _sse("houses", {"topRevision": last_top})
                while True:
                    time.sleep(1)
                    top = store.top_revision()
                    if top > last_top:
                        last_top = top
                        _sse("houses", {"topRevision": top})
                    if time.monotonic() - last_heartbeat >= 60:
                        handler.wfile.write(b": ping\n\n")
                        handler.wfile.flush()
                        last_heartbeat = time.monotonic()
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                pass
            finally:
                handler.close_connection = True
            return True

        # ---- 集合级 ----
        # b79：日常增量只拿摘要（房号/revision/媒体数/墓碑），不拿密码和媒体数组。
        if path == f"{PREFIX}/changes" and method == "GET":
            if not auth_house():
                return True
            q = _q(handler)
            since = int(q["since"]) if q.get("since", "").isdigit() else None
            until = int(q["until"]) if q.get("until", "").isdigit() else None
            try:
                page_size = max(1, min(500, int(q.get("pageSize") or 500)))
            except ValueError:
                page_size = 500
            try:
                payload = store.changes(since=since, until=until,
                                        cursor=q.get("cursor") or None,
                                        limit=page_size)
            except ValueError:
                return send(400, {"ok": False, "error": "bad_cursor",
                                  "detail": "分页游标无效，请重新从第一页拉取"})
            envelope = {"ok": True, **payload}
            canonical = {k: v for k, v in envelope.items() if k != "serverTime"}
            raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode("utf-8")
            etag = '"' + hashlib.sha1(raw).hexdigest() + '"'
            if (handler.headers.get("If-None-Match") or "").strip() == etag:
                handler.send_response(304)
                handler.send_header("ETag", etag)
                handler.send_header("Cache-Control", "no-store")
                handler.end_headers()
                return True
            return handler._send(envelope, 200, {"ETag": etag, "Cache-Control": "no-store"})

        # b79：启动/24h 兜底房号快照；只回 roomKey/revision/houseUid/mediaCount。
        # pageSize/cursor 可选：不传保持旧行为，传了客户端必须翻到 complete=true。
        if path == f"{PREFIX}/keys" and method == "GET":
            if not auth_house():
                return True
            q = _q(handler)
            try:
                page_size = int(q.get("pageSize") or 0)
            except ValueError:
                page_size = 0
            limit = page_size if page_size > 0 else None
            try:
                payload = store.keys_snapshot(limit=limit,
                                              cursor=q.get("cursor") or None)
            except ValueError:
                return send(400, {"ok": False, "error": "bad_cursor",
                                  "detail": "房号快照游标无效，请重新从第一页拉取"})
            envelope = {"ok": True, **payload}
            canonical = {k: v for k, v in envelope.items() if k != "serverTime"}
            raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode("utf-8")
            etag = '"' + hashlib.sha1(raw).hexdigest() + '"'
            if (handler.headers.get("If-None-Match") or "").strip() == etag:
                handler.send_response(304)
                handler.send_header("ETag", etag)
                handler.send_header("Cache-Control", "no-store")
                handler.end_headers()
                return True
            return handler._send(envelope, 200, {"ETag": etag, "Cache-Control": "no-store"})

        if path == f"{PREFIX}/houses" and method == "GET":
            if not auth_house():
                return True
            q = _q(handler)
            since = int(q["since"]) if q.get("since", "").isdigit() else None
            until = int(q["until"]) if q.get("until", "").isdigit() else None
            include_deleted = q.get("includeDeleted") in ("1", "true")
            deleted_only = q.get("deletedOnly") in ("1", "true")
            try:
                deleted_offset = max(0, int(q.get("deletedOffset") or 0))
            except ValueError:
                deleted_offset = 0
            try:
                page = max(1, int(q.get("page") or 1))
            except ValueError:
                page = 1
            try:
                page_size = int(q.get("pageSize") or 0)
            except ValueError:
                page_size = 0
            page_size = max(1, min(500, page_size or 200))
            offset = (page - 1) * page_size
            try:
                payload = store.list_houses(since=since, include_deleted=include_deleted,
                                            offset=offset, limit=page_size, until=until,
                                            deleted_only=deleted_only,
                                            deleted_offset=deleted_offset,
                                            cursor=q.get("cursor") or None)
            except ValueError:
                # 坏游标/坏参数是客户端问题，不能冒成 500；让客户端清游标重拉第一页。
                return send(400, {"ok": False, "error": "bad_cursor",
                                  "detail": "分页游标无效，请重新从第一页拉取"})
            envelope = {"ok": True, **payload}
            # ETag 必须基于稳定内容；serverTime 每次请求都变，不能参与摘要。
            canonical = {k: v for k, v in envelope.items() if k != "serverTime"}
            raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode("utf-8")
            etag = '"' + hashlib.sha1(raw).hexdigest() + '"'
            if (handler.headers.get("If-None-Match") or "").strip() == etag:
                handler.send_response(304)
                handler.send_header("ETag", etag)
                handler.send_header("Cache-Control", "no-store")
                handler.end_headers()
                return True
            return handler._send(envelope, 200, {"ETag": etag, "Cache-Control": "no-store"})

        if path in (f"{PREFIX}/houses", f"{PREFIX}/houses:batch") and method == "POST":
            if not auth_house():
                return True
            body = handler._read_json()
            if body is None:
                return send(400, {"ok": False, "error": "bad_json"})
            operator = str(body.get("operator") or "未知用户")
            origin = str(body.get("originDeviceId") or "")
            default_scope = str(body.get("notifyScope") or "all").lower()
            default_user_token = str(body.get("notifyUserToken") or "")
            top_expected = body.get("expectedRevision")
            top_expected = int(top_expected) if isinstance(top_expected, int) else None
            items = body.get("houses") if path.endswith(":batch") else [body]
            results = []
            for it in items:
                room_key = str(it.get("roomKey") or "") if isinstance(it, dict) else ""
                if not isinstance(it, dict):
                    results.append({"ok": False, "roomKey": room_key,
                                    "error": "bad_request",
                                    "detail": "item must be object"})
                    continue
                # 批量条目自己的 expectedRevision 优先；顶层仅作兼容旧客户端的兜底。
                item_expected = it.get("expectedRevision")
                expected = (int(item_expected) if isinstance(item_expected, int)
                            else top_expected)
                item_scope = str(it.get("notifyScope") or default_scope).lower()
                item_token = str(it.get("notifyUserToken") or default_user_token)
                try:
                    doc = store.upsert_house(
                        it, operator=operator, origin_device_id=origin,
                        expected_revision=expected,
                        notify_scope=item_scope,
                        notify_user_token=item_token,
                        create_only=bool(it.get("createOnly") or body.get("createOnly")),
                        force=bool(it.get("force") or body.get("force")),
                        merge_duplicate=bool(it.get("mergeDuplicate", body.get("mergeDuplicate"))))
                    # 带回完整权威 doc，客户端一次请求即拿到服务器回写的 revision/
                    # 时间戳/媒体，无需再 getObject，单条与 batch 结构一致
                    results.append({"ok": True, "roomKey": doc["roomKey"],
                                    "revision": doc["revision"], "house": doc,
                                    "mergedDuplicate": bool(doc.get("mergedDuplicate"))})
                except Exception as e:  # 冲突等回传错误码，客户端刷新重试
                    name = type(e).__name__
                    if "StaleHouse" in name:
                        code = "stale_house"
                        detail = "这条房源已在其他设备删除并重新收录，旧页面不能覆盖新房"
                        results.append({"ok": False, "roomKey": room_key,
                                        "error": code, "detail": detail,
                                        "house": getattr(e, "existing", None) or None,
                                        "expectedHouseUid": getattr(e, "expected_uid", ""),
                                        "actualHouseUid": getattr(e, "actual_uid", "")})
                        continue
                    if "DuplicateHouse" in name:
                        code = "duplicate_room"
                        detail = f"房号 {it.get('roomKey') or ''} 已存在，同一座同一房号不能重复添加"
                    elif "FieldConflict" in name:
                        code = "field_conflict"
                        detail = "同一字段已被其他设备修改，请确认是否仍然覆盖"
                        results.append({"ok": False, "roomKey": room_key,
                                        "error": code, "detail": detail,
                                        "conflicts": getattr(e, "conflicts", [])})
                        continue
                    elif "RevisionConflict" in name:
                        code = "revision_conflict"
                        detail = str(e)[:200]
                    else:
                        code = "bad_request"
                        detail = str(e)[:200]
                    results.append({"ok": False, "roomKey": room_key,
                                    "error": code, "detail": detail})
            _spawn_deliver(store, hub)
            return send(200, {"ok": all(r["ok"] for r in results), "results": results})

        # ---- 单套房：解析 roomKey（可能含中文，URL 已编码）----
        rest = path[len(PREFIX) + len("/houses"):]
        rest = urllib.parse.unquote(rest)
        if rest and method == "GET" and not rest.startswith("/"):
            return send(404, {"ok": False, "error": "not_found"})
        segs = [s for s in rest.strip("/").split("/") if s]

        if len(segs) == 2 and segs[1] == "move" and method == "POST":
            if not auth_house():
                return True
            body = handler._read_json()
            if body is None:
                return send(400, {"ok": False, "error": "bad_json"})
            try:
                doc = store.move_house(
                    segs[0], body,
                    operator=str(body.get("operator") or "未知用户"),
                    origin_device_id=str(body.get("originDeviceId") or ""),
                    force=bool(body.get("force")),
                    expected_revision=(int(body["expectedRevision"])
                                       if isinstance(body.get("expectedRevision"), int) else None),
                    notify_scope=str(body.get("notifyScope") or "all"),
                    notify_user_token=str(body.get("notifyUserToken") or ""),
                    expected_house_uid=str(body.get("houseUid") or ""))
                _spawn_deliver(store, hub)
                return send(200, {"ok": True, "roomKey": doc["roomKey"],
                                  "revision": doc["revision"], "house": doc})
            except Exception as e:
                name = type(e).__name__
                if "StaleHouse" in name:
                    return send(409, {"ok": False, "error": "stale_house",
                                      "detail": "房源已在其他设备删除并重新收录",
                                      "house": getattr(e, "existing", None) or None})
                if "DuplicateHouse" in name:
                    return send(409, {"ok": False, "error": "duplicate_room",
                                      "detail": f"房号 {body.get('roomKey') or ''} 已存在"})
                if "FieldConflict" in name:
                    return send(409, {"ok": False, "error": "field_conflict",
                                      "detail": "同一字段已被其他设备修改",
                                      "conflicts": getattr(e, "conflicts", [])})
                if "HouseNotFound" in name:
                    return send(404, {"ok": False, "error": "not_found"})
                if "RevisionConflict" in name:
                    return send(409, {"ok": False, "error": "revision_conflict",
                                      "detail": str(e)[:200]})
                return send(400, {"ok": False, "error": "move_failed",
                                  "detail": str(e)[:200]})

        if len(segs) == 1 and method == "GET":
            if not auth_house():
                return True
            doc = store.get_house(segs[0])
            return send(200 if doc else 404, doc or {"ok": False, "error": "not_found"})

        if len(segs) == 1 and method == "DELETE":
            if not auth_house():
                return True
            body = handler._read_json() or {}
            operator = str(body.get("operator") or "未知用户")
            origin = str(body.get("originDeviceId") or "")
            # 硬删：服务器库与本地一并移除，不进回收站；COS 媒体实体本轮保留不动
            try:
                doc = store.hard_delete(
                    segs[0], operator, origin,
                    expected_house_uid=str(body.get("houseUid") or ""),
                    expected_revision=(int(body["expectedRevision"])
                                       if isinstance(body.get("expectedRevision"), int) else None),
                    force=bool(body.get("forceDelete") or body.get("force") or False))
            except Exception as e:
                if "StaleHouse" in type(e).__name__:
                    return send(409, {"ok": False, "error": "stale_house",
                                      "detail": "房源已在其他设备删除并重新收录，旧删除请求已拒绝",
                                      "house": getattr(e, "existing", None) or None})
                if "RevisionConflict" in type(e).__name__:
                    current = store.get_house(segs[0], with_media=False) or {}
                    return send(409, {
                        "ok": False, "error": "revision_conflict",
                        "detail": "房源刚被其他设备改过；如仍要删除，请确认后再次提交",
                        "currentRevision": int(getattr(e, "actual", 0) or 0),
                        "updatedBy": current.get("updatedBy", ""),
                        "updatedAt": current.get("updatedAt", ""),
                        "house": current or None})
                raise
            _spawn_deliver(store, hub)
            return send(200, {"ok": True, **doc})

        if len(segs) == 2 and segs[1] == "restore" and method == "POST":
            if not auth_house():
                return True
            body = handler._read_json() or {}
            operator = str(body.get("operator") or "未知用户")
            origin = str(body.get("originDeviceId") or "")
            try:
                doc = store.set_deleted(
                    segs[0], False, operator, origin,
                    expected_house_uid=str(body.get("houseUid") or ""),
                    expected_revision=(int(body["expectedRevision"])
                                       if isinstance(body.get("expectedRevision"), int) else None))
            except Exception as e:
                if "StaleHouse" in type(e).__name__:
                    return send(409, {"ok": False, "error": "stale_house",
                                      "detail": "房源已被重新收录，旧恢复请求已拒绝",
                                      "house": getattr(e, "existing", None) or None})
                raise
            _spawn_deliver(store, hub)
            return send(200, {"ok": True, **doc})

        if len(segs) == 2 and segs[1] == "ledger" and method == "GET":
            if not auth_house():
                return True
            return send(200, {"ok": True, "roomKey": segs[0],
                              "ledger": store.ledger(segs[0])})

        if len(segs) == 2 and segs[1] == "ledger" and method == "POST":
            if not auth_house():
                return True
            body = handler._read_json() or {}
            operator = str(body.get("operator") or "未知用户")
            events = body.get("events") if isinstance(body.get("events"), list) else [body]
            results = []
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                try:
                    res = store.append_ledger_event(
                        segs[0], ev, operator=operator,
                        expected_house_uid=str(body.get("houseUid") or ""))
                    results.append({"ok": True, **res})
                except Exception as e:
                    results.append({"ok": False, "error": "bad_request",
                                    "detail": str(e)[:200]})
            return send(200, {"ok": all(r["ok"] for r in results), "results": results})

        return send(404, {"ok": False, "error": "not_found"})
    except Exception:
        import logging
        logging.getLogger("house-api").exception("house 路由异常 path=%s", path)
        return send(500, {"ok": False, "error": "server_error"})
