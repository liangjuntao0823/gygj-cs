#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务端分享页渲染：单房 / 合集 / 公开选房列表。

H5 由服务端直接输出完整 HTML（微信不执行 JS），媒体与二维码走带签名的
/api/public/media 路由；og:title / og:description / og:image 用于微信卡片。
"""

from __future__ import annotations

import json
import time
import urllib.parse
from typing import Any

import h5_templates as tpl


def _origin(handler: Any) -> str:
    proto = (handler.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip()
    host = (handler.headers.get("X-Forwarded-Host") or handler.headers.get("Host") or "")
    return f"{proto}://{host}".rstrip("/")


def media_url(origin: str, rel: str, token: str,
              signer: Any = None, room_key: str = "") -> str:
    """媒体地址；脱敏模式把房号换成不可逆别名，源码里不出现真实房号。"""
    if signer and room_key and rel:
        segs = [s for s in str(rel).replace("\\", "/").split("/") if s]
        if len(segs) >= 2 and segs[0] in ("houses", "share"):
            segs[1] = signer.room_alias(room_key)
            rel = "/".join(segs)
    return f"{origin}/api/public/media/{urllib.parse.quote(rel)}?t={urllib.parse.quote(token)}"


def _asset_url(store: Any, origin: str, token: str, rel: str, share_id: int) -> str:
    """脱敏媒体：不透明资产别名，路径里没有房号和文件名。"""
    if share_id:
        asset = store.register_share_asset(share_id, rel)
        if asset:
            return (f"{origin}/api/public/media/a/{urllib.parse.quote(asset)}"
                    f"?t={urllib.parse.quote(token)}")
    return media_url(origin, rel, token)


def page_url(origin: str, token: str) -> str:
    # b44 短链；旧 /api/public/h5 链接仍可访问。
    return f"{origin}/s/{urllib.parse.quote(token)}?v={int(time.time())}"


def _display_room_no(tower: int, room_no: str) -> str:
    prefix = "2-" if int(tower or 1) == 2 else "1-"
    raw = str(room_no or "")
    for p in ("1-", "2-"):
        if raw.startswith(p):
            raw = raw[2:]
    return prefix + raw


def _layout_title(layout: str, room_no: str) -> str:
    suffix = "".join(ch for ch in str(room_no or "") if not ch.isdigit() and ch not in "- . /")
    title = layout or "房源"
    if suffix and ("上" not in title and "下" not in title) and not title.endswith(suffix):
        title += " · " + suffix
    return title


def _watermark_html(wm: dict[str, Any] | None) -> str:
    if not isinstance(wm, dict) or not wm.get("enabled"):
        return ""
    text = str(wm.get("text") or "").strip()
    if not text:
        return ""
    position = str(wm.get("position") or "bottomRight")
    x = max(0, int(wm.get("offsetX") or 0))
    y = max(0, int(wm.get("offsetY") or 0))
    placement = {
        "bottomRight": f"right:{x}px;bottom:{y}px;",
        "bottomLeft": f"left:{x}px;bottom:{y}px;",
        "topRight": f"right:{x}px;top:{y}px;",
        "topLeft": f"left:{x}px;top:{y}px;",
    }.get(position, f"right:{x}px;bottom:{y}px;")
    opacity = max(0.0, min(1.0, float(wm.get("opacity") or 0.5)))
    size = max(8, min(48, int(wm.get("fontSize") or 14)))
    return (f'<div class="wm" style="position:absolute;{placement}color:rgba(255,255,255,{opacity});'
            f'font-size:{size}px;font-weight:500;line-height:1;text-shadow:0 1px 2px rgba(0,0,0,.35);'
            f'pointer-events:none;user-select:none;z-index:2;max-width:70%;overflow:hidden;'
            f'text-overflow:ellipsis;white-space:nowrap;">{tpl.esc(text)}</div>')


def _track_script(origin: str, token: str, room: str, mode: str) -> str:
    # 脱敏页面不能把房号写进 JS/localStorage；服务端按分享记录回填房号。
    visible_room = "" if mode == "masked" else room
    room_js = json.dumps(visible_room, ensure_ascii=False)
    mode_js = json.dumps(mode, ensure_ascii=False)
    base = json.dumps(f"{origin}/api/public/track?t={urllib.parse.quote(token)}", ensure_ascii=False)
    return f'''<script>(function(){{try{{var u={base};var k='gy_tk_'+encodeURIComponent({room_js})+'_'+encodeURIComponent({mode_js});var now=Date.now(),last=0;try{{last=parseInt(localStorage.getItem(k)||'0',10)||0;}}catch(e){{}}if(now-last<30000)return;try{{localStorage.setItem(k,String(now));}}catch(e){{}}var r=(document.referrer||'').slice(0,120);var img=new Image();img.src=u+'&room='+encodeURIComponent({room_js})+'&mode='+encodeURIComponent({mode_js})+'&ref='+encodeURIComponent(r);}}catch(e){{}}}})();</script>'''


def _room_view(store: Any, origin: str, token: str, room_key: str, mode: str,
               share_id: int = 0) -> dict[str, Any] | None:
    doc = store.public_single(room_key, mode=mode)
    if not doc:
        return None
    rk = doc["roomKey"]
    media = sorted(doc.get("media") or [],
                   key=lambda m: (0 if m["kind"] == "video" else 1, m.get("sortOrder", 0)))
    images = [m for m in media if m["kind"] != "video"]
    videos = [m for m in media if m["kind"] == "video"]
    signer = store.share_signer if mode == "masked" else None
    if mode == "masked" and share_id:
        image_urls = [_asset_url(store, origin, token, m["objectKey"], share_id)
                      for m in images]
    else:
        image_urls = [media_url(origin, m["objectKey"], token, signer, rk) for m in images]
    video_tags = []
    for m in videos:
        if mode == "masked" and share_id:
            video_url = _asset_url(store, origin, token, m["objectKey"], share_id)
            thumb_rel = store.media.find_share_asset(rk, m["fileName"] + ".vthumb.jpg")
            thumb_url = (_asset_url(store, origin, token, thumb_rel, share_id)
                         if thumb_rel else video_url)
        else:
            video_url = media_url(origin, m["objectKey"], token, signer, rk)
            thumb_rel = store.media.find_share_asset(rk, m["fileName"] + ".vthumb.jpg")
            thumb_url = media_url(origin, thumb_rel, token, signer, rk) if thumb_rel else video_url
        video_tags.append(tpl.video_tag(video_url, thumb_url))
    cover_rel = store.media.find_share_asset(rk, "cover.jpg")
    if not cover_rel and images:
        cover_rel = images[0]["objectKey"]
    if mode == "masked" and share_id:
        cover = _asset_url(store, origin, token, cover_rel, share_id) if cover_rel else ""
    else:
        cover = media_url(origin, cover_rel, token, signer, rk) if cover_rel else ""
    display = _display_room_no(doc.get("tower", 1), doc.get("roomNo", "")) if mode == "full" else ""
    return {
        "roomKey": rk,
        "displayRoomNo": display,
        "layout": doc.get("layout") or "房源",
        "title": _layout_title(doc.get("layout") or "房源", doc.get("roomNo", "")),
        "price": int(doc.get("price") or 0),
        "priceText": f"¥{int(doc.get('price') or 0)}",
        "landlord": doc.get("landlord") or "",
        "password": doc.get("password") or "",
        "remark": doc.get("remark") or "",
        "video_tags": video_tags,
        "image_urls": image_urls,
        "cover_url": cover,
    }


def _qr(store: Any, origin: str, token: str, owner: str = "") -> str:
    profile = store.profile_get(owner)
    rel = profile.get("qrPath") or ""
    if rel and store.media.read_rel(rel):
        return media_url(origin, rel, token)
    return ""


def render_single(store: Any, handler: Any, token: str, room_key: str,
                  mode: str, wm: dict[str, Any] | None = None,
                  share_id: int = 0, owner: str = "",
                  display_name: str = "", display_phone: str = "",
                  share_url_override: str = "") -> str:
    origin = _origin(handler)
    profile = store.profile_get(owner)
    name = display_name or profile.get("name") or ""
    phone = display_phone or profile.get("phone") or ""
    room = _room_view(store, origin, token, room_key, mode, share_id)
    if not room:
        return tpl.simple_error("该房源暂不可见", "房源已出租或已下架，请联系房东获取最新房源。")
    share_url = share_url_override or page_url(origin, token)
    wm_html = _watermark_html(wm)
    track = _track_script(origin, token, room_key, mode)
    contact = f"{name}-{phone}" if phone else name
    if mode == "full":
        desc = (f"{room['priceText']} · {room['landlord']}\n{contact}"
                if room["landlord"] else f"{room['priceText']}\n{contact}")
        title = f"{room['displayRoomNo']} · {room['title']}"
        return tpl.full_single(title, desc, room, name, phone, room["video_tags"],
                               room["image_urls"], room["cover_url"], _qr(store, origin, token, owner),
                               share_url, wm_html, track)
    desc = f"利保米兰公馆\n{contact}"
    # 微信聊天卡片标题用“小区 · 户型”，不再只显示一个“复式”；
    # 正文保留姓名电话，旧版个人信息卡片观感由自定义域名 + HTTPS 恢复。
    # b44：微信卡片标题带上名片姓名，恢复“个人信息卡片”的观感；没填名片时只显示小区+户型。
    title = f"{name + ' · ' if name else ''}利保米兰公馆 · {room['title']}"
    return tpl.masked_single(title, desc, name, phone, room["video_tags"],
                             room["image_urls"], room["cover_url"], _qr(store, origin, token, owner),
                             share_url, wm_html, track)


def render_collection(store: Any, handler: Any, token: str,
                      room_keys: list[str], mode: str,
                      wm: dict[str, Any] | None = None,
                      share_id: int = 0, owner: str = "",
                      display_name: str = "", display_phone: str = "") -> str:
    origin = _origin(handler)
    profile = store.profile_get(owner)
    name = display_name or profile.get("name") or ""
    phone = display_phone or profile.get("phone") or ""
    rooms = []
    for rk in room_keys:
        room = _room_view(store, origin, token, rk, mode, share_id)
        if room:
            rooms.append(room)
    if not rooms:
        return tpl.simple_error("该分享暂不可见", "房源已出租或已下架，请联系房东获取最新房源。")
    share_url = page_url(origin, token)
    cover = rooms[0]["cover_url"]
    track = _track_script(origin, token, "collection", mode)
    return tpl.collection(rooms, mode, name, phone, cover, _qr(store, origin, token, owner),
                          share_url, _watermark_html(wm), track)


def render_list(store: Any, handler: Any, token: str, mode: str = "masked",
                wm: dict[str, Any] | None = None,
                share_id: int = 0, owner: str = "",
                display_name: str = "", display_phone: str = "") -> str:
    origin = _origin(handler)
    profile = store.profile_get(owner)
    name = display_name or profile.get("name") or ""
    phone = display_phone or profile.get("phone") or ""
    rooms = []
    for doc in store.public_rooms(mode="masked"):
        rk = doc["roomKey"]
        cover_rel = store.media.find_share_asset(rk, "cover.jpg")
        if not cover_rel:
            first_img = next((m for m in doc.get("media") or [] if m["kind"] != "video"), None)
            cover_rel = first_img["objectKey"] if first_img else ""
        cover_url = (_asset_url(store, origin, token, cover_rel, share_id)
                     if (share_id and cover_rel) else
                     media_url(origin, cover_rel, token, store.share_signer, rk) if cover_rel else "")
        rooms.append({
            "roomKey": rk, "layout": doc.get("layout") or "房源",
            "cover_url": cover_url,
            "share_url": f"{page_url(origin, token)}&roomKey={urllib.parse.quote(rk)}",
        })
    cover = rooms[0]["cover_url"] if rooms else ""
    track = _track_script(origin, token, "rooms", "rooms")
    return tpl.rooms_list(rooms, name, phone, _qr(store, origin, token, owner),
                          page_url(origin, token), cover, _watermark_html(wm), track)
