#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公寓管家 · 统一推送中心（notify-hub）
=====================================
整体思路（用户 2026-11-24 拍板）：

* **通道后（本模块）**：以「用户」为单位，每个用户绑定自己手机的 Bark 设备 key
  （一人可绑多台），通知事件只投递给归属用户的设备，用户之间天然隔离，不会串推。
* **通道前（业务模块）**：电表值守是第一个 producer，只负责把“某用户的低电量/拉闸/
  测试”事件交给 `HubRuntime.dispatch(...)`；以后到期提醒、收租提醒等按同一接口接入，
  不再各写一套 Bark 投递与设备名单。

部署形态（测试期最稳方案）：作为纯标准库模块被同机 `meter_api.py` import，挂载在
**已公网放行的 8082** 端口 `/api/notify/*`，不新开端口、不改云安全组；数据落在
`notify.json`（600）。模块本身不依赖 meter_watch，未来规模变大可原样拆成独立进程/服务。

HTTP 路由由 `route_request(handler, method, path, hub)` 以鸭子类型方式挂到现有
BaseHTTPRequestHandler（复用其 `_send/_read_json`），单测可用 FakeHandler 直接驱动。

注意：Bark 设备 key 属于敏感凭据，只存服务器 600 文件，不写 git、不进日志明文
（日志与 API 出参一律 `mask_key` 脱敏）。
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("notify-hub")

MAX_DEVICES_PER_USER = 10
MAX_EVENTS_PER_USER = 50       # 磁盘每用户最多保留事件
EVENTS_RETURN = 20             # API 最近事件返回条数
# 超过这个时间仍是 pending 的历史事件视为“旧记录未回写”，界面不再显示“发送中”。
STALE_PENDING_SECONDS = 600
MAX_REMINDERS_PER_SOURCE = 5000 # 每台设备最多上报的未来提醒（经营提醒按房量放大）
# 超过 7 天才彻底丢弃；6 小时～7 天之间的提醒照常补发，正文标【补发】，
# 避免电脑关机一晚/周末离线后，第二天的收租提醒被静默吞掉。
REMINDER_EXPIRE_SEC = 7 * 24 * 3600
REMINDER_LATE_SEC = 6 * 3600   # 超过这个时间才补发的，标题加【补发】
REMINDER_INFLIGHT_SEC = 180    # 投递中的租约，进程异常后 3 分钟可重试
REMINDER_MAX_ATTEMPTS = 5      # 单条提醒最多尝试 5 轮，避免 Bark 故障时无限重试
DEDUP_WINDOW_SEC = 300         # 同用户同文案 5 分钟内指纹去重（防重启/多出口重复推）
DEDUP_LOOKBACK = 10
ENROLL_WINDOW_SEC = 600
ENROLL_MAX_FAILS = 10
CHANNEL_ORDER = ("bark", "wechat", "wecom")
CHANNEL_NAMES = {"bark": "BARK", "wechat": "微信公众号", "wecom": "企业微信"}
HTTP_TIMEOUT = 8.0

PREFIX = "/api/notify"

_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
_BARK_RESERVED = {"push", "info", "ping", "devices", "register", "health", "api", "notify"}
_UNSET = object()

WECOM_MODULES = ("system", "meter", "house", "todo", "business")
WECOM_MODULE_LABELS = {
    "system": "系统通知",
    "meter": "电表告警",
    "house": "房源动态",
    "todo": "待办提醒",
    "business": "经营提醒",
}
DEFAULT_WECOM_RELAY = "http://127.0.0.1:8090"


# 通知文案模板：用户可在 App 内自定义主标题/副标题/正文/是否显示时间；未自定义时用下列默认值。
# 正文支持占位符：{label} 房号、{remain} 剩余电量、{threshold} 阈值、{uid} 户号、{time} 时间。
# 支持中文占位符（如 {房号}、{房号不含座号}）和原有英文键。
_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")

DEFAULT_TEMPLATES: dict[str, dict[str, dict[str, Any]]] = {
    "meter": {
        "low": {
            "title": "【电表低电量】",
            "subtitle": "",
            "body": "{label} 剩余 {remain} 度（阈值 {threshold} 度），请及时充值。{time}",
            "showTime": True,
        },
        "off": {
            "title": "【电表拉闸】",
            "subtitle": "",
            "body": "{label} 电表已拉闸，请及时处理。{time}",
            "showTime": True,
        },
    }
}


def normalize_template(raw: Any, default: dict[str, Any]) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    return {
        "title": str(raw.get("title") or default["title"]).strip()[:120],
        "subtitle": str(raw.get("subtitle") or "").strip()[:120],
        "body": str(raw.get("body") or default["body"]).strip()[:1000],
        "showTime": bool(raw.get("showTime", default.get("showTime", True))),
    }


def render_text(text: str, variables: dict[str, Any]) -> str:
    """占位符替换 + 清理时间隐藏后遗留的空格/空括号/悬空标点。

    保留用户在正文里打的换行（\\n）：只对单行内部折叠多余空白、清理悬空标点，
    不再把跨行的换行压成空格；占位符被清空后变空的整行直接剔除。
    """
    def _repl(m: re.Match) -> str:
        return str(variables.get(m.group(1), ""))
    text = str(text or "")
    # 旧模板可能直接写中文「{房号}」；统一按 room 别名替换，避免只能显示户号。
    text = text.replace("{房号}", str(variables.get("房号") or variables.get("room") or ""))
    s = _PLACEHOLDER_RE.sub(_repl, text)
    lines: list[str] = []
    for ln in s.split("\n"):
        ln = re.sub(r"[ \t]+", " ", ln)
        ln = ln.replace("（ ）", "").replace("( )", "")
        ln = re.sub(r"\s+([，。；：、）])", r"\1", ln)
        ln = re.sub(r"（\s*）|\(\s*\)", "", ln)
        ln = ln.rstrip()
        if ln.strip():
            lines.append(ln)
    return "\n".join(lines).strip()


def time_string(ts: float | None = None) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts if ts is not None else time.time()))


def _fmt_ts(ts: float) -> str:
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(float(ts)))
    except Exception:
        return ""


def truncate_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节数截断，避免中文被切成半个字。企业微信 text 上限 2048 字节。"""
    raw = str(text or "").encode("utf-8")
    if len(raw) <= max_bytes:
        return str(text or "")
    return raw[:max_bytes].decode("utf-8", "ignore")


def _read_env_file(path: str) -> dict[str, str]:
    """读取 KEY=VALUE 形式的 600 环境文件；不执行、不展开变量。"""
    out: dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key:
                    out[key] = val
    except FileNotFoundError:
        pass
    except Exception:
        log.warning("读取企微环境文件失败：%s", path, exc_info=True)
    return out


def wecom_setup_token() -> str:
    """后台代理企微中继时使用的访问密钥；只从环境或 600 文件读取。"""
    env = str(os.environ.get("WECOM_SETUP_TOKEN") or "").strip()
    if env:
        return env
    path = str(os.environ.get("WECOM_ENV_FILE") or "/opt/wecom-push/wecom.env")
    values = _read_env_file(path)
    return str(values.get("WECOM_SETUP_TOKEN") or values.get("SETUP_TOKEN") or "").strip()



# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def now_ts() -> float:
    return time.time()


def iso_now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def mask_key(k: Any) -> str:
    s = str(k or "")
    if not s:
        return ""
    if len(s) <= 10:
        return "****"
    return f"{s[:4]}…{s[-4:]}"


def parse_bark_key(raw: Any) -> str:
    """宽容解析用户粘贴的 Bark 内容：纯 key、完整推送 URL、文本中夹带 URL、无 scheme 的 host/key 均可。"""
    s = str(raw or "").strip().strip('"').strip()
    if not s:
        return ""
    # 1) 文本任意位置出现 http(s) 链接：直接取域名后第一段合法 key
    m = re.search(r"https?://[^\s\"'<>]+?/([A-Za-z0-9._-]{8,128})(?:/|\b|$)", s, re.IGNORECASE)
    if m and m.group(1).lower() not in _BARK_RESERVED:
        return m.group(1)
    # 2) 无 scheme 的 host/key/标题，或本身就是 key/URL
    candidate = s
    if "://" in candidate:
        # 仅当字符串以 scheme 开头时用 urlparse 路径首段，避免“中文前缀 + URL”被误切
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", candidate):
            try:
                seg = (urllib.parse.urlparse(candidate).path or "").strip("/").split("/")[0]
            except Exception:
                seg = ""
            if seg:
                candidate = seg
    elif "/" in candidate:
        head, rest = candidate.split("/", 1)
        # 第一段像域名/host 时取后面的 key 段；否则视为 “key/标题/正文”
        if ("." in head or ":" in head) and rest:
            candidate = rest.strip("/").split("/")[0]
        else:
            candidate = head
    candidate = candidate.strip().strip("/")
    if candidate.lower() in _BARK_RESERVED:
        return ""
    if _KEY_RE.match(candidate):
        return candidate
    m = re.search(r"[A-Za-z0-9]{16,32}", candidate)
    return m.group(0) if m else ""


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_json_file(path: Path, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception:
        log.warning("notify.json 读取失败，按空库处理：%s", path, exc_info=True)
        return default


def default_bark_sender(base: str, device_key: str, payload: dict[str, Any],
                        timeout: float = HTTP_TIMEOUT) -> tuple[bool, int, dict[str, Any]]:
    """真实 Bark /push 投递器；返回 (是否成功, HTTP状态码, 响应字典)。不抛异常。"""
    try:
        req = urllib.request.Request(
            f"{base.rstrip('/')}/push",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310（自建 Bark，地址来自服务器 600 配置）
            status = int(getattr(resp, "status", 200) or 200)
            obj = json.loads(resp.read().decode("utf-8", "replace"))
        return (obj.get("code") == 200), status, obj if isinstance(obj, dict) else {}
    except Exception as e:  # 投递失败不能打断业务轮询
        log.warning("Bark 投递异常 key=%s err=%s", mask_key(device_key), e)
        return False, 0, {"error": str(e)[:200]}


# ---------------------------------------------------------------------------
# 存储：notify.json（600）。结构 {"version":1,"users":{token:user},"username_index":{lower:token}}
# ---------------------------------------------------------------------------

class HubStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.lock = threading.RLock()

    def doc(self) -> dict[str, Any]:
        d = _read_json_file(self.path, None)
        if not isinstance(d, dict) or not isinstance(d.get("users"), dict):
            d = {"version": 1, "users": {}, "username_index": {}}
        if not isinstance(d.get("username_index"), dict):
            d["username_index"] = {}
        return d

    def save(self, d: dict[str, Any]) -> None:
        _atomic_write_json(self.path, d)

    def get_user(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        with self.lock:
            u = self.doc()["users"].get(token)
            return u if isinstance(u, dict) else None

    def counts(self) -> tuple[int, int]:
        with self.lock:
            d = self.doc()
            users = d["users"]
            devices = sum(len(u.get("devices") or []) for u in users.values() if isinstance(u, dict))
            return len(users), devices

    # ---- b54：被管理员删除的用户令牌墓碑 ----
    # 账号删除后 tenants.json 里的令牌会被删除，普通鉴权只会回 401，App 无法区分
    # “没绑定”与“被管理员断开”。这里在 notify.json 留一份令牌哈希墓碑，鉴权先查它，
    # 命中就回 403 + user_revoked，App 才能弹固定提示。
    def is_token_revoked(self, token: str) -> bool:
        if not token:
            return False
        digest = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
        with self.lock:
            revoked = self.doc().get("revoked")
            return isinstance(revoked, dict) and digest in revoked

    def revoke_tokens(self, tokens: list[str], username: str = "") -> int:
        now = iso_now()
        count = 0
        with self.lock:
            doc = self.doc()
            revoked = doc.get("revoked")
            if not isinstance(revoked, dict):
                revoked = {}
            for token in tokens:
                token = str(token or "").strip()
                if not token:
                    continue
                digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
                revoked[digest] = {"revokedAt": now, "username": str(username or "")}
                count += 1
            doc["revoked"] = revoked
            self.save(doc)
        return count


# ---------------------------------------------------------------------------
# 运行时：注册 / 档案 / 偏好 / 设备 / 事件投递
# ---------------------------------------------------------------------------

class HubRuntime:
    def __init__(self, data_path: str | Path, config: dict[str, Any] | None = None,
                 sender: Callable[..., tuple[bool, int, dict[str, Any]]] | None = None):
        self.store = HubStore(data_path)
        # 直接持有 meter Store.svc dict 引用：服务器配置变更 restart 后生效；测试可传普通 dict
        self.config = config if isinstance(config, dict) else {}
        self._sender = sender or default_bark_sender
        # 业务板块准入校验：由服务启动时注入（如房源板块 house_access=False 时禁止 house 通知）。
        # 签名 (notify_user_token, module) -> allowed；未注入时一律放行（兼容旧部署）。
        self.access_checker: Callable[[str, str], bool] | None = None
        # b55：Bark 首绑不再让用户填授权码。meter_api 注入三个回调：
        # 1) 判断 Bearer 是不是本服务器已绑定的租户持久令牌；
        # 2) 该租户是否已经关联过通知用户；
        # 3) 新通知用户建好后，把 nt_ 令牌写回租户，后续换机/加设备直接复用。
        self.tenant_token_checker: Callable[[str], bool] | None = None
        self.tenant_notify_token: Callable[[str], str | None] | None = None
        self.tenant_linker: Callable[[str, str], None] | None = None

    # ---- b54：被管理员删除的用户令牌墓碑（委托 HubStore）----
    def is_token_revoked(self, token: str) -> bool:
        return self.store.is_token_revoked(token)

    def revoke_tokens(self, tokens: list[str], username: str = "") -> int:
        return self.store.revoke_tokens(tokens, username=username)

    # ---- 配置（复用 meter service.json 的 enroll_code / bark_base，也支持 notify_ 前缀覆盖）----

    def _cfg(self, key: str, default: Any = None) -> Any:
        v = self.config.get(key)
        return v if v not in (None, "") else default

    def code_ok(self, code: str) -> bool:
        expected = str(self._cfg("notify_enroll_code") or self._cfg("enroll_code") or "")
        if not expected:
            return False
        return hmac.compare_digest(str(code or "").strip(), expected)

    def bark_base(self) -> str:
        return str(self._cfg("notify_bark_base") or self._cfg("bark_base")
                   or "http://127.0.0.1:8081").rstrip("/")

    # ---- 企业微信通道（自建中继）----
    @staticmethod
    def _wecom_user_cfg(user: dict[str, Any]) -> dict[str, Any]:
        cfg = user.get("wecom") if isinstance(user.get("wecom"), dict) else {}
        modules = cfg.get("modules") if isinstance(cfg.get("modules"), dict) else {}
        clean_modules = {}
        for module in WECOM_MODULES:
            # b64：系统通知不再提供独立开关，始终跟随企微通道开启。
            clean_modules[module] = True if module == "system" else (modules.get(module, True) is not False)
        return {
            "enabled": cfg.get("enabled") is True,
            "userId": str(cfg.get("userId") or "").strip()[:128],
            "modules": clean_modules,
            "verifiedAt": str(cfg.get("verifiedAt") or ""),
            "lastOkAt": str(cfg.get("lastOkAt") or ""),
            "lastError": str(cfg.get("lastError") or "")[:300],
            "updatedAt": str(cfg.get("updatedAt") or ""),
        }

    def _wecom_global(self, doc: dict[str, Any] | None = None) -> dict[str, Any]:
        settings = self._admin_push(doc) if doc is not None else self._admin_push()
        return settings.get("wecom") or {}

    def _wecom_ready(self, user: dict[str, Any], module: str | None = None,
                     global_cfg: dict[str, Any] | None = None) -> bool:
        """企微是否可发：全局开 + 用户开 + 有 UserID + 板块开。不检查 Bark 设备。"""
        if not self._push_allowed(user):
            return False
        cfg = self._wecom_user_cfg(user)
        g = global_cfg if isinstance(global_cfg, dict) else self._wecom_global()
        if not g.get("enabled") or not cfg["enabled"] or not cfg["userId"]:
            return False
        if module and cfg["modules"].get(str(module), True) is False:
            return False
        return True

    def _wecom_public(self, user: dict[str, Any], global_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = self._wecom_user_cfg(user)
        g = global_cfg if isinstance(global_cfg, dict) else self._wecom_global()
        qr_available = bool(str(g.get("followQrData") or "").strip()
                            or str(g.get("followQrUrl") or "").strip())
        return {
            "enabled": cfg["enabled"],
            "userId": cfg["userId"],
            "modules": cfg["modules"],
            "verifiedAt": cfg["verifiedAt"],
            "lastOkAt": cfg["lastOkAt"],
            "lastError": cfg["lastError"],
            "globalEnabled": bool(g.get("enabled")),
            "channelConfigured": bool(g.get("enabled") and cfg["enabled"] and cfg["userId"]),
            "followQrAvailable": qr_available,
            "followQrUpdatedAt": str(g.get("followQrUpdatedAt") or ""),
        }

    # ---- 档案视图（出参脱敏，绝不含完整 bark_key）----

    @staticmethod
    def _event_channels(ev: dict[str, Any]) -> list[dict[str, Any]]:
        """把一条事件里各通道的真实结果整理成统一列表，供 App/后台显示来源通道。"""
        out: list[dict[str, Any]] = []
        total = int(ev.get("total") or 0)
        sent = int(ev.get("sent") or 0)
        results = ev.get("results") if isinstance(ev.get("results"), list) else []
        if total > 0 or results:
            err = ""
            for r in results:
                if isinstance(r, dict) and not r.get("ok"):
                    err = str(r.get("error") or r.get("status") or "Bark 发送失败")[:200]
                    break
            ok = total > 0 and sent >= total and not err
            out.append({
                "key": "bark", "name": CHANNEL_NAMES["bark"], "ok": bool(ok),
                "status": "sent" if ok else ("partial" if sent > 0 else "failed"),
                "sent": sent, "total": total, "error": err,
            })
        wx = ev.get("wechat") if isinstance(ev.get("wechat"), dict) else {}
        if wx:
            if wx.get("skipped") is True:
                st = "skipped"
            elif wx.get("ok") is True:
                st = "sent"
            else:
                st = "failed"
            out.append({
                "key": "wechat", "name": CHANNEL_NAMES["wechat"],
                "ok": bool(wx.get("ok")), "status": st,
                "error": str(wx.get("error") or "")[:200],
            })
        wc = ev.get("wecom") if isinstance(ev.get("wecom"), dict) else {}
        if wc:
            if wc.get("skipped") is True:
                st = "skipped"
            elif wc.get("ok") is True:
                st = "sent"
            else:
                st = "failed"
            out.append({
                "key": "wecom", "name": CHANNEL_NAMES["wecom"],
                "ok": bool(wc.get("ok")), "status": st,
                "error": str(wc.get("error") or wc.get("message") or "")[:200],
            })
        return out

    def channels_status(self, user_token: str) -> dict[str, Any]:
        """App 通道总览用的聚合状态：一次请求返回 BARK/微信/企微，不再让客户端拆三套配置。"""
        doc = self.store.doc()
        user = doc.get("users", {}).get(str(user_token or ""))
        if not isinstance(user, dict):
            return {"ok": False, "error": "unknown_user"}
        prefs = user.get("prefs") if isinstance(user.get("prefs"), dict) else {}
        push_allowed = prefs.get("pushEnabled", True) is not False
        devices = [d for d in (user.get("devices") or [])
                   if isinstance(d, dict) and d.get("bark_key")]
        enabled_devices = [d for d in devices if d.get("enabled") is not False]
        bark_enabled = push_allowed and prefs.get("enabled", True) is not False
        bark_configured = bool(enabled_devices)
        last_ok = max([float(d.get("last_ok_at") or 0) for d in enabled_devices] or [0])
        bark_error = next((str(d.get("last_error") or "") for d in enabled_devices
                           if d.get("last_error")), "")
        if not push_allowed:
            bark_state, bark_reason = "gray", "用户推送权限已关闭"
        elif not devices:
            bark_state, bark_reason = "gray", "未绑定 Bark 接收设备"
        elif not enabled_devices:
            bark_state, bark_reason = "gray", "Bark 接收设备已全部停用"
        elif not bark_enabled:
            bark_state, bark_reason = "gray", "Bark 总开关已关闭"
        elif bark_error:
            bark_state, bark_reason = "red", bark_error[:200]
        elif last_ok <= 0:
            bark_state, bark_reason = "red", "已绑定设备，但还没有成功投递记录，请点测试"
        else:
            bark_state, bark_reason = "green", "最近成功投递 " + _fmt_ts(last_ok)
        bark_detail = f"{len(enabled_devices)}/{len(devices)} 台设备启用"

        wx = user.get("wechat") if isinstance(user.get("wechat"), dict) else {}
        wx_providers = wx.get("providers") if isinstance(wx.get("providers"), dict) else {}
        wx_active = [k for k in self.WECHAT_PROVIDERS
                     if isinstance(wx_providers.get(k), dict)
                     and wx_providers[k].get("enabled") is True
                     and self._wechat_provider_configured(k, wx_providers[k])]
        wx_configured = bool(wx_active)
        wx_enabled = push_allowed and wx.get("enabled") is True
        wx_last_ok = str(wx.get("lastOkAt") or "")
        wx_error = str(wx.get("lastError") or "")
        if not push_allowed:
            wx_state, wx_reason = "gray", "用户推送权限已关闭"
        elif not wx_configured:
            if any(isinstance(wx_providers.get(k), dict) and wx_providers[k].get("enabled") is True
                   for k in self.WECHAT_PROVIDERS):
                wx_state, wx_reason = "gray", "已启用微信公众号渠道，但关键参数未填写完整"
            else:
                wx_state, wx_reason = "gray", "未配置微信公众号渠道"
        elif not wx_enabled:
            wx_state, wx_reason = "gray", "微信公众号总开关已关闭"
        elif wx_error:
            wx_state, wx_reason = "red", wx_error[:200]
        elif wx_last_ok:
            wx_state, wx_reason = "green", "最近成功测试 " + wx_last_ok
        else:
            wx_state, wx_reason = "red", "已配置渠道，但还没有成功测试记录，请点测试"
        wx_detail = "、".join(wx_active) if wx_active else "未配置渠道"

        g = self._admin_push(doc).get("wecom") or {}
        wc = self._wecom_user_cfg(user)
        wc_global = bool(g.get("enabled"))
        wc_configured = bool(wc_global and wc["userId"])
        wc_enabled = bool(push_allowed and wc_global and wc["enabled"] and wc["userId"])
        wc_last_ok = wc.get("lastOkAt") or wc.get("verifiedAt") or ""
        wc_error = wc.get("lastError") or ""
        if not push_allowed:
            wc_state, wc_reason = "gray", "用户推送权限已关闭"
        elif not wc_global:
            wc_state, wc_reason = "gray", "后台未开启企业微信通道"
        elif not wc["userId"]:
            wc_state, wc_reason = "gray", "未填写企业微信 UserID"
        elif not wc["enabled"]:
            wc_state, wc_reason = "gray", "企业微信用户开关未打开"
        elif wc_error:
            wc_state, wc_reason = "red", wc_error[:200]
        elif wc_last_ok:
            wc_state, wc_reason = "green", "最近成功发送 " + wc_last_ok
        else:
            wc_state, wc_reason = "red", "已接入，但还没有成功发送记录，请点测试"
        wc_detail = "UserID " + wc["userId"] if wc["userId"] else "未填 UserID"

        items = [
            {"key": "bark", "name": CHANNEL_NAMES["bark"], "state": bark_state,
             "configured": bark_configured, "enabled": bark_enabled,
             "healthy": bark_state == "green", "reason": bark_reason,
             "detail": bark_detail, "lastError": bark_error},
            {"key": "wechat", "name": CHANNEL_NAMES["wechat"], "state": wx_state,
             "configured": wx_configured, "enabled": wx_enabled,
             "healthy": wx_state == "green", "reason": wx_reason,
             "detail": wx_detail, "lastError": wx_error,
             "providerCount": len(wx_active)},
            {"key": "wecom", "name": CHANNEL_NAMES["wecom"], "state": wc_state,
             "configured": wc_configured, "enabled": wc_enabled,
             "healthy": wc_state == "green", "reason": wc_reason,
             "detail": wc_detail, "lastError": wc_error},
        ]
        active = [x["name"] for x in items if x["state"] == "green"]
        if not push_allowed:
            summary = "用户推送权限已关闭，Bark / 微信 / 企微全部停止"
        elif active:
            if active == [CHANNEL_NAMES["wecom"]] and bark_configured and not bark_enabled:
                summary = "Bark 已关闭，但企业微信仍可单独收"
            elif active == [CHANNEL_NAMES["wechat"]] and bark_configured and not bark_enabled:
                summary = "Bark 已关闭，但微信公众号仍可单独收"
            else:
                summary = "当前有效通道：" + " + ".join(active)
        else:
            summary = "当前没有可用通道，请查看下方原因"
        warnings = [f"{x['name']}：{x['reason']}" for x in items if x["state"] == "red"]
        return {"ok": True, "pushEnabled": push_allowed, "channels": items, "active": active,
                "summary": summary, "warnings": warnings,
                "serverTime": iso_now()}

    def public_view(self, user: dict[str, Any], include_events: bool = True) -> dict[str, Any]:
        devices = [{
            "deviceId": d.get("device_id", ""),
            "sourceDeviceId": d.get("source_device_id", ""),
            "name": d.get("name", ""),
            "platform": d.get("platform", ""),
            "serverBase": d.get("server_base", ""),
            "enabled": d.get("enabled", True) is not False,
            "modules": d.get("modules", {}) if isinstance(d.get("modules"), dict) else {},
            "keyMasked": mask_key(d.get("bark_key")),
            "addedAt": d.get("added_at", ""),
            "lastOkAt": d.get("last_ok_at", 0),
            "lastError": d.get("last_error", ""),
        } for d in user.get("devices", []) if isinstance(d, dict)]
        prefs = dict(user.get("prefs") or {}) if isinstance(user.get("prefs"), dict) else {}
        prefs["pushEnabled"] = prefs.get("pushEnabled", True) is not False
        prefs["enabled"] = prefs.get("enabled", True) is not False
        # b43：微信分板块开关缺省为开，兼容 b42 之前只有 Bark 模块开关的旧档案。
        wechat_modules = dict(prefs.get("wechatModules") or {}) if isinstance(prefs.get("wechatModules"), dict) else {}
        for module in ("meter", "house", "todo", "business"):
            wechat_modules.setdefault(module, True)
        prefs["wechatModules"] = wechat_modules
        # 企微板块开关缺省为开；顶层只回公开状态，不回 relay secret。
        wecom_modules = {}
        raw_wecom = user.get("wecom") if isinstance(user.get("wecom"), dict) else {}
        raw_wmods = raw_wecom.get("modules") if isinstance(raw_wecom.get("modules"), dict) else {}
        for module in WECOM_MODULES:
            wecom_modules[module] = True if module == "system" else (raw_wmods.get(module, True) is not False)
        prefs["wecomModules"] = wecom_modules
        view: dict[str, Any] = {
            "ok": True,
            "token": user.get("token", ""),
            "username": user.get("username", ""),
            # b50：后台角色（admin/normal/single）。App 用它决定「后台与运营」里
            # 只对管理员展示“远程配置 / 后台密码”，缺省按普通用户处理。
            "role": str(user.get("role") or "normal"),
            "createdAt": user.get("created_at", ""),
            "updatedAt": user.get("updated_at", ""),
            "prefs": prefs,
            "devices": devices,
            "devicesCount": len(devices),
            "wecom": self._wecom_public(user),
        }
        if include_events:
            # b44：历史事件可能因旧版写回 bug停在 pending，界面会永远显示“发送中”。
            # 这里按投递结果和事件年龄做一次只读归一化：新事件照实显示，超时的旧 pending 标成 stale。
            events = []
            now = now_ts()
            for raw_ev in (user.get("events", []) or [])[-EVENTS_RETURN:]:
                if not isinstance(raw_ev, dict):
                    continue
                ev = dict(raw_ev)
                if str(ev.get("status") or "") == "pending":
                    sent_n = int(ev.get("sent") or 0)
                    total_n = int(ev.get("total") or 0)
                    if total_n > 0 and sent_n >= total_n:
                        ev["status"] = "sent"
                    elif total_n > 0 and sent_n > 0:
                        ev["status"] = "partial"
                    elif now - float(ev.get("ts") or 0) > STALE_PENDING_SECONDS:
                        ev["status"] = "stale"
                ev["channels"] = self._event_channels(ev)
                events.append(ev)
            view["events"] = events[::-1]
        return view

    # ---- 注册 / 更新 ----

    @staticmethod
    def _map_device_source_locked(user: dict[str, Any], source_device_id: str,
                                  device_name: str = "") -> bool:
        """把 App 的本机安装标识（house originDeviceId）映射到一台 Bark 设备。

        绑定/新增设备时由 _upsert_device 直接写入；已绑定但旧数据没有映射时，
        这里做一次兼容补齐：优先按同名设备，其次在账号只有一台设备时直接认领。
        多台设备且同名时不猜，避免把 A 手机的房源动作错排到 B 手机上。
        """
        src = str(source_device_id or "").strip()[:64]
        if not src:
            return False
        devices = [d for d in user.get("devices", []) if isinstance(d, dict)]
        for d in devices:
            if str(d.get("source_device_id") or "") == src:
                return True
        name = str(device_name or "").strip()[:60]
        if name:
            matched = [d for d in devices if str(d.get("name") or "") == name]
            if len(matched) == 1:
                matched[0]["source_device_id"] = src
                return True
        if len(devices) == 1:
            devices[0]["source_device_id"] = src
            return True
        return False

    @staticmethod
    def _upsert_device(user: dict[str, Any], key: str, name: str,
                       platform: str, server_base: str,
                       source_device_id: str = "") -> str | None:
        src = str(source_device_id or "").strip()[:64]
        for d in user.setdefault("devices", []):
            if isinstance(d, dict) and d.get("bark_key") == key:
                if name:
                    d["name"] = name
                if platform:
                    d["platform"] = platform
                if server_base:
                    d["server_base"] = server_base
                if src:
                    d["source_device_id"] = src
                return None
        if len(user["devices"]) >= MAX_DEVICES_PER_USER:
            return "device_limit"
        user["devices"].append({
            "device_id": "dv_" + secrets.token_hex(6),
            "bark_key": key,
            "source_device_id": src,
            "name": name or "我的 iPhone",
            "platform": platform or "ios",
            "server_base": server_base or "",
            "enabled": True,
            "modules": {},
            "added_at": iso_now(),
            "last_ok_at": 0,
            "last_error": "",
        })
        return None

    def _rename_locked(self, doc: dict[str, Any], user: dict[str, Any], new_name: str) -> str | None:
        new_name = str(new_name or "").strip()[:40]
        if not new_name or new_name == user.get("username"):
            return None
        idx = doc["username_index"]
        low = new_name.lower()
        other = idx.get(low)
        if other and other != user.get("token") and other in doc["users"]:
            return "username_exists"
        old_low = str(user.get("username") or "").lower()
        if old_low and idx.get(old_low) == user.get("token"):
            idx.pop(old_low, None)
        user["username"] = new_name
        idx[low] = user["token"]
        return None

    def register(self, code: str = "", token: str = "", username: str = "",
                 bark_key: str = "", device_name: str = "", platform: str = "",
                 server_base: str = "", source_device_id: str = "",
                 tenant_token: str = "") -> tuple[dict[str, Any] | None, str | None]:
        """返回 (脱敏用户档案, 错误码)。token 有效=已登录更新（加/换设备、改名）；
        b55：tenant_token 有效=App 已绑定服务器，用持久令牌直接建档/复用通知用户，不再凭接入码。"""
        tenant_token = str(tenant_token or "").strip()
        if tenant_token:
            mapped = ""
            if self.tenant_notify_token:
                mapped = str(self.tenant_notify_token(tenant_token) or "").strip()
            # 已关联过通知用户就按该用户走更新；没有关联则按新用户建档。
            token = mapped
        username = str(username or "").strip()[:40]
        key = parse_bark_key(bark_key)
        dname = str(device_name or "").strip()[:60] or "我的 iPhone"
        plat = str(platform or "").strip()[:20] or "ios"
        sbase = str(server_base or "").strip()[:200]

        with self.store.lock:
            doc = self.store.doc()
            users, idx = doc["users"], doc["username_index"]
            existing = users.get(token) if token else None
            # 租户已绑定服务器、但历史通知档案没有回写 mapping 时，按用户名认领已有通知用户，
            # 避免用户换机/重装后收到「用户名已被占用」而卡死在首绑。
            if tenant_token and existing is None and username:
                mapped_by_name = idx.get(username.lower())
                if mapped_by_name in users:
                    token = str(mapped_by_name)
                    existing = users.get(token)

            if isinstance(existing, dict):
                err = self._rename_locked(doc, existing, username)
                if err:
                    return None, err
                if bark_key and not key:
                    return None, "invalid_bark_key"
                if key:
                    err = self._upsert_device(existing, key, dname, plat, sbase,
                                              source_device_id)
                    if err:
                        return None, err
                elif source_device_id:
                    # 已绑定但未重绑的旧设备：带 token 调 register 即可补上本机映射。
                    self._map_device_source_locked(existing, source_device_id, dname)
                existing["updated_at"] = iso_now()
                users[token] = existing
                self.store.save(doc)
                log.info("用户档案更新 token=%s devices=%d", mask_key(token), len(existing.get("devices", [])))
                return self.public_view(existing), None

            # 新用户注册：有服务器持久令牌时直接放行；否则仍走接入码（兼容旧 App/旧部署）。
            if not tenant_token and not self.code_ok(code):
                return None, "invalid_code"
            if not key:
                return None, "invalid_bark_key"
            if not username:
                username = "用户" + secrets.token_hex(2)
            if idx.get(username.lower()) in users:
                return None, "username_exists"

            nt = "nt_" + secrets.token_hex(20)
            now = iso_now()
            user = {
                "token": nt,
                "username": username,
                "created_at": now,
                "updated_at": now,
                "devices": [],
                "prefs": {"enabled": True,
                          "modules": {"meter": True, "house": True, "todo": True, "business": True},
                          "wechatModules": {"meter": True, "house": True, "todo": True, "business": True}},
                "events": [],
            }
            self._upsert_device(user, key, dname, plat, sbase, source_device_id)
            users[nt] = user
            idx[username.lower()] = nt
            self.store.save(doc)
            if tenant_token and self.tenant_linker:
                try:
                    self.tenant_linker(tenant_token, nt)
                except Exception:
                    log.exception("通知用户回写租户失败 tenant=%s", mask_key(tenant_token))
            log.info("新推送用户登记 username=%s token=%s devices=%d",
                     username[:20], mask_key(nt), len(user["devices"]))
            return self.public_view(user), None

    def set_prefs(self, token: str, enabled: Any = _UNSET, modules: dict | None = None,
                  username: str = _UNSET,
                  wechat_modules: dict | None = None,
                  push_enabled: Any = _UNSET) -> tuple[dict[str, Any] | None, str | None]:  # type: ignore[assignment]
        with self.store.lock:
            doc = self.store.doc()
            user = doc["users"].get(token)
            if not isinstance(user, dict):
                return None, "unauthorized"
            if username is not _UNSET:
                err = self._rename_locked(doc, user, str(username or ""))
                if err:
                    return None, err
            prefs = user.setdefault("prefs", {"enabled": True, "modules": {}})
            if enabled is not _UNSET:
                prefs["enabled"] = bool(enabled)
            if push_enabled is not _UNSET:
                prefs["pushEnabled"] = bool(push_enabled)
            if isinstance(modules, dict):
                cur = prefs.get("modules") if isinstance(prefs.get("modules"), dict) else {}
                for k, v in list(modules.items())[:32]:
                    kk = str(k)[:32]
                    if isinstance(v, bool):
                        cur[kk] = v
                prefs["modules"] = cur
            if isinstance(wechat_modules, dict):
                wcur = prefs.get("wechatModules") if isinstance(prefs.get("wechatModules"), dict) else {}
                for k, v in list(wechat_modules.items())[:32]:
                    kk = str(k)[:32]
                    if isinstance(v, bool):
                        wcur[kk] = v
                prefs["wechatModules"] = wcur
            # 只有某个板块的三条通道都不可用时才清掉该板块待发提醒；
            # Bark 总开关关闭但微信/企微仍可用时，提醒必须继续保留并投递。
            if enabled is not _UNSET or isinstance(modules, dict) or isinstance(wechat_modules, dict):
                bark_map = prefs.get("modules") if isinstance(prefs.get("modules"), dict) else {}
                wx_map = prefs.get("wechatModules") if isinstance(prefs.get("wechatModules"), dict) else {}
                wecom_global = self._wecom_global(doc)
                push_allowed = prefs.get("pushEnabled", True) is not False
                bark_global_on = prefs.get("enabled", True) is not False
                all_rem = user.get("reminders") if isinstance(user.get("reminders"), dict) else {}
                for off in ("todo", "business"):
                    bark_active = push_allowed and bark_global_on and bark_map.get(off, True) is not False
                    wx_active = push_allowed and (wx_map.get(off, True) is not False) and self._wechat_ready(user)
                    wecom_active = push_allowed and self._wecom_ready(user, off, wecom_global)
                    if not bark_active and not wx_active and not wecom_active:
                        for src in [k for k, v in all_rem.items()
                                    if isinstance(v, list) and v
                                    and isinstance(v[0], dict)
                                    and str(v[0].get("module") or "todo") == off]:
                            all_rem.pop(src, None)
                user["reminders"] = all_rem
            user["updated_at"] = iso_now()
            doc["users"][token] = user
            self.store.save(doc)
            return self.public_view(user), None

    # ---- 待办提醒：App 上报未来到点的提醒，服务端到点经 Bark 投递 ----
    def replace_reminders(self, token: str, source: str, raw: Any,
                          module: str = "todo") -> tuple[dict[str, Any] | None, str | None]:
        """按设备来源替换提醒清单；同一账号多台手机互不覆盖各自提醒。

        module=todo 待办提醒；module=business 经营提醒（收租/租期/包租/水电）。
        服务端只存到点要推的文案与时间，不存经营台账本身。
        """
        if not isinstance(raw, list):
            return None, "bad_reminders"
        mod = str(module or "todo").strip().lower()
        if mod not in ("todo", "business"):
            return None, "bad_module"
        src = str(source or "").strip()[:64] or "default"
        now = now_ts()
        clean: list[dict[str, Any]] = []
        with self.store.lock:
            doc = self.store.doc()
            user = doc["users"].get(token)
            if not isinstance(user, dict):
                return None, "unauthorized"
            all_rem = user.get("reminders")
            if not isinstance(all_rem, dict):
                all_rem = {}
            existing = {
                str(r.get("id")): r for r in (all_rem.get(src) or [])
                if isinstance(r, dict) and r.get("id")
            }
            for item in raw[:MAX_REMINDERS_PER_SOURCE]:
                if not isinstance(item, dict):
                    continue
                rid = str(item.get("id") or "").strip()[:80]
                if not rid:
                    continue
                try:
                    due = float(item.get("dueAt") or item.get("due_at") or 0)
                except (TypeError, ValueError):
                    continue
                if due <= 0:
                    continue
                # 已经过去太久的提醒不再补推，避免用户离线几天后一次收到一堆旧待办
                if due < now - REMINDER_EXPIRE_SEC:
                    continue
                body = str(item.get("body") or "").strip()[:1000]
                if not body:
                    continue
                title = str(item.get("title") or "待办提醒").strip()[:120] or "待办提醒"
                old = existing.get(rid)
                sent_at = None
                if old and abs(float(old.get("due_at") or 0) - due) <= 1:
                    sent_at = old.get("sent_at")
                clean.append({"id": rid, "due_at": due, "title": title, "body": body,
                              "module": mod, "sent_at": sent_at, "updated_at": now})
            all_rem[src] = clean
            user["reminders"] = all_rem
            # 待办上报也带本机 source；旧账号只有一台设备时可顺手补上房源去重映射。
            if src != "default":
                self._map_device_source_locked(user, src)
            user["updated_at"] = iso_now()
            doc["users"][token] = user
            self.store.save(doc)
        return {"ok": True, "count": len(clean), "source": src}, None

    def run_due_reminders(self, now: float | None = None, limit: int = 50) -> int:
        """到点扫描待办提醒并投递；由 meter-watch 常驻 worker 每 tick 调用。"""
        now = float(now if now is not None else time.time())
        claimed: list[tuple[str, str, str, str, str, str]] = []
        with self.store.lock:
            doc = self.store.doc()
            changed = False
            wecom_global = self._wecom_global(doc)
            for token, user in doc["users"].items():
                if not isinstance(user, dict):
                    continue
                prefs = user.get("prefs") if isinstance(user.get("prefs"), dict) else {}
                if prefs.get("pushEnabled", True) is False:
                    continue
                bark_global_on = prefs.get("enabled", True) is not False
                modules = prefs.get("modules") if isinstance(prefs.get("modules"), dict) else {}
                all_rem = user.get("reminders")
                if not isinstance(all_rem, dict):
                    continue
                # 同一账号多台设备会各自上报同一批经营提醒；id 是业务键（房号+日期+类型），
                # 本轮按 id 只允许一个来源领取，避免同一条 Bark 推两次。
                seen_ids: set[str] = set()
                for src, items in all_rem.items():
                    if not isinstance(items, list) or not items:
                        continue
                    mod = str(items[0].get("module") or "todo") if isinstance(items[0], dict) else "todo"
                    wx_modules = prefs.get("wechatModules") if isinstance(prefs.get("wechatModules"), dict) else {}
                    bark_active = bark_global_on and modules.get(mod, True) is not False
                    wx_active = (wx_modules.get(mod, True) is not False) and self._wechat_ready(user)
                    wecom_active = self._wecom_ready(user, mod, wecom_global)
                    if not bark_active and not wx_active and not wecom_active:
                        continue
                    for r in items:
                        if not isinstance(r, dict) or r.get("sent_at"):
                            continue
                        rid = str(r.get("id") or "")
                        if rid and rid in seen_ids:
                            continue
                        try:
                            due = float(r.get("due_at") or 0)
                        except (TypeError, ValueError):
                            due = 0
                        if due <= 0 or due > now:
                            continue
                        if now - due > REMINDER_EXPIRE_SEC:
                            r["sent_at"] = now
                            r["status"] = "expired"
                            changed = True
                            continue
                        inflight = float(r.get("in_flight_at") or 0)
                        if inflight and now - inflight < REMINDER_INFLIGHT_SEC:
                            continue
                        attempts = int(r.get("attempts") or 0) + 1
                        if attempts > REMINDER_MAX_ATTEMPTS:
                            r["sent_at"] = now
                            r["status"] = "failed_too_many_attempts"
                            changed = True
                            continue
                        r["in_flight_at"] = now
                        r["attempts"] = attempts
                        r["status"] = "sending"
                        changed = True
                        if rid:
                            seen_ids.add(rid)
                        title = str(r.get("title") or "待办提醒")
                        body = str(r.get("body") or "")
                        if now - due > REMINDER_LATE_SEC:
                            title = "【补发】" + title
                            if body:
                                body = "（补发：原定 " + time.strftime(
                                    "%m-%d %H:%M", time.localtime(due)) + "）\n" + body
                        claimed.append((token, rid, title, body, mod, str(src)))
                        # 不再每来源只取一条：同来源几十条同时到点时，旧逻辑 30 秒一条
                        # 会把当天收租提醒拖到第二天。这里按 limit 批量领取，发送在锁外。
                        if len(claimed) >= limit:
                            break
                    if len(claimed) >= limit:
                        break
                if len(claimed) >= limit:
                    break
            if changed:
                self.store.save(doc)

        sent = 0
        for token, rid, title, body, mod, src in claimed:
            try:
                # event_type 带上提醒 ID，避免两条同文案提醒被 5 分钟指纹去重
                res = self.dispatch(token, mod, mod + "_" + rid[:20], title, body,
                                    data={"reminderId": rid})
            except Exception:
                log.exception("待办提醒投递异常 user=%s id=%s", mask_key(token), rid)
                res = {"ok": False, "reason": "exception"}
            ok = bool(res.get("ok"))
            if ok:
                sent += 1
            with self.store.lock:
                doc = self.store.doc()
                user = doc["users"].get(token)
                if isinstance(user, dict):
                    all_rem = user.get("reminders")
                    if isinstance(all_rem, dict):
                        # 只回写领取它的来源，避免两个来源同 id 时后写覆盖前一个。
                        items = all_rem.get(src)
                        if isinstance(items, list):
                            for r in items:
                                if not isinstance(r, dict) or str(r.get("id") or "") != rid:
                                    continue
                                r.pop("in_flight_at", None)
                                if ok:
                                    r["sent_at"] = now
                                    r["status"] = "sent"
                                elif res.get("reason") in ("unknown_user", "no_device", "user_disabled",
                                                            "module_disabled", "module_access_denied",
                                                            "no_channel"):
                                    r["sent_at"] = now
                                    r["status"] = "suppressed:" + str(res.get("reason"))
                                else:
                                    r["status"] = "retry"
                                break
                        self.store.save(doc)
        if claimed:
            log.info("待办提醒本轮处理 %d 条，成功 %d 条", len(claimed), sent)
        return sent

    def remove_device(self, token: str, device_id: str = "", bark_key: str = "") -> dict[str, Any] | None:
        key = parse_bark_key(bark_key) if bark_key else ""
        with self.store.lock:
            doc = self.store.doc()
            user = doc["users"].get(token)
            if not isinstance(user, dict):
                return None
            before = len(user.get("devices", []))
            kept = []
            for d in user.get("devices", []):
                if not isinstance(d, dict):
                    continue
                if device_id and d.get("device_id") == device_id:
                    continue
                if key and d.get("bark_key") == key:
                    continue
                kept.append(d)
            if len(kept) != before:
                user["devices"] = kept
                user["updated_at"] = iso_now()
                self.store.save(doc)
            return self.public_view(user)

    def clear_bark_devices(self, token: str) -> dict[str, Any] | None:
        """后台移除某用户的全部 Bark 设备（不删除账号，不影响微信/企微）。"""
        with self.store.lock:
            doc = self.store.doc()
            user = doc["users"].get(str(token or ""))
            if not isinstance(user, dict):
                return None
            user["devices"] = []
            user["updated_at"] = iso_now()
            self.store.save(doc)
            return self.public_view(user)

    # ---- 设备级模块开关 / 板块准入 ----

    @staticmethod
    def device_allows(device: dict[str, Any], module: str) -> bool:
        """单台设备是否接收某板块：设备总开关 + 设备自己的模块开关（缺省=允许）。"""
        if not isinstance(device, dict) or not device.get("bark_key"):
            return False
        if device.get("enabled") is False:
            return False
        modules = device.get("modules") if isinstance(device.get("modules"), dict) else {}
        return modules.get(str(module), True) is not False

    @staticmethod
    def _push_allowed(user: dict[str, Any]) -> bool:
        """用户级推送权限：关闭后 Bark/微信/企微全部停止；缺省开启。"""
        prefs = user.get("prefs") if isinstance(user.get("prefs"), dict) else {}
        return prefs.get("pushEnabled", True) is not False

    @staticmethod
    def _module_channels(user: dict[str, Any], module: str) -> tuple[bool, bool]:
        """返回 (Bark 板块开关, 微信板块开关)，缺省均为开。"""
        prefs = user.get("prefs") if isinstance(user.get("prefs"), dict) else {}
        bark = prefs.get("modules") if isinstance(prefs.get("modules"), dict) else {}
        wechat = prefs.get("wechatModules") if isinstance(prefs.get("wechatModules"), dict) else {}
        return (bark.get(str(module), True) is not False,
                wechat.get(str(module), True) is not False)

    @staticmethod
    def _wechat_ready(user: dict[str, Any]) -> bool:
        """用户推送权限开启、微信公众号总开关已开且至少有一个渠道已启用。"""
        if not HubRuntime._push_allowed(user):
            return False
        cfg = user.get("wechat") if isinstance(user.get("wechat"), dict) else {}
        if cfg.get("enabled") is not True:
            return False
        providers = cfg.get("providers") if isinstance(cfg.get("providers"), dict) else {}
        for key in ("serverChan", "pushPlus", "wxPusher", "miao"):
            p = providers.get(key)
            if (isinstance(p, dict) and p.get("enabled") is True
                    and HubRuntime._wechat_provider_configured(key, p)):
                return True
        return False

    def set_device_prefs(self, token: str, device_id: str,
                         enabled: Any = _UNSET, modules: dict | None = None,
                         name: Any = _UNSET) -> tuple[dict[str, Any] | None, str | None]:  # type: ignore[assignment]
        """后台管理单台设备：总开关 / 按板块开关 / 备注名。"""
        device_id = str(device_id or "").strip()
        if not device_id:
            return None, "device_id_required"
        with self.store.lock:
            doc = self.store.doc()
            user = doc["users"].get(token)
            if not isinstance(user, dict):
                return None, "unauthorized"
            target = None
            for d in user.get("devices", []):
                if isinstance(d, dict) and str(d.get("device_id") or "") == device_id:
                    target = d
                    break
            if target is None:
                return None, "device_not_found"
            if enabled is not _UNSET:
                target["enabled"] = bool(enabled)
            if name is not _UNSET:
                new_name = str(name or "").strip()[:60]
                if new_name:
                    target["name"] = new_name
            if isinstance(modules, dict):
                cur = target.get("modules") if isinstance(target.get("modules"), dict) else {}
                for k, v in list(modules.items())[:32]:
                    kk = str(k)[:32]
                    if isinstance(v, bool):
                        cur[kk] = v
                target["modules"] = cur
            user["updated_at"] = iso_now()
            doc["users"][token] = user
            self.store.save(doc)
            return self.public_view(user), None

    def _module_access_allowed(self, user_token: str, module: str) -> bool:
        """业务板块准入（如房源 house_access）优先于推送中心的模块开关。"""
        if module == "system" or self.access_checker is None:
            return True
        try:
            return bool(self.access_checker(str(user_token or ""), str(module or "")))
        except Exception:
            log.warning("通知板块准入校验异常 user=%s module=%s", mask_key(user_token), module, exc_info=True)
            return False

    # ---- 事件投递 ----

    @staticmethod
    def _fingerprint(user_token: str, module: str, event_type: str, title: str, body: str) -> str:
        raw = "|".join([user_token, module, event_type, title, body])
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]

    @staticmethod
    def _trim_events(user: dict[str, Any]) -> None:
        evs = user.get("events")
        if isinstance(evs, list) and len(evs) > MAX_EVENTS_PER_USER:
            user["events"] = evs[-MAX_EVENTS_PER_USER:]

    def _suppressed_locked(self, doc: dict[str, Any], user: dict[str, Any], module: str,
                           event_type: str, title: str, body: str, data: dict | None,
                           reason: str) -> dict[str, Any]:
        """开关关闭/无设备等未实际下发也落一条事件，方便 App「最近投递」排查。调用方持锁。"""
        event = {
            "id": "ev_" + secrets.token_hex(8), "ts": now_ts(), "at": iso_now(),
            "module": module, "type": event_type, "title": title, "body": body,
            "data": data if isinstance(data, dict) else {}, "status": reason,
            "sent": 0, "total": 0, "results": [],
        }
        user.setdefault("events", []).append(event)
        self._trim_events(user)
        self.store.save(doc)
        return {"ok": False, "reason": reason, "sent": 0, "total": 0, "event_id": event["id"]}

    @staticmethod
    def _group(module: str) -> str:
        return {"system": "公寓管家-通道", "meter": "公寓管家-电表",
                "house": "公寓管家-房源", "todo": "公寓管家-待办",
                "business": "公寓管家-经营提醒"}.get(
                    module, f"公寓管家-{module}")
    # ---- b41/b45 后台推送定制（全局，对所有设备生效）----
    # notify.json 顶层 adminPush:
    #   channels: {"bark": {"module:event": {...}}, "wechat": {...}}
    #   groupMode: module | event | custom   （只影响 Bark 分组）
    #   icon: 默认全局 Bark 图标 URL
    #   groupIcons: {groupName: iconURL}
    # 模板支持占位符 {title}=原通知主标题, {body}=原正文, {module}, {event}, {time}，
    # 以及 dispatch/broadcast 传入 data 里的标量字段（电表：{label}{uid}{remain}{threshold}）。
    ADMIN_CHANNELS = ("bark", "wechat", "wecom")

    # 后台「推送文案」占位符说明：后台编辑框旁边直接展示，避免只看到 {xxx} 却不知道取什么值。
    # 通用说明按板块可覆盖；事件额外占位符在 ADMIN_EVENT_CATALOG 的 placeholderDocs 里补充。
    ADMIN_PLACEHOLDER_DOCS = {
        "{title}": "套用本模板前的原始标题",
        "{body}": "套用本模板前的原始正文",
        "{time}": "本次发送时间，格式：11-30 14:05",
    }
    ADMIN_MODULE_PLACEHOLDER_DOCS = {
        "system": {
            "{title}": "系统通知原始标题（通道测试/管理员通知）",
            "{body}": "系统通知原始正文",
        },
        "meter": {
            "{title}": "电表告警原始标题（如：【电表低电量】【电表拉闸】）",
            "{body}": "电表告警原始正文（本次告警的完整默认文案）",
        },
        "house": {
            "{title}": "房源通知原始标题（含房号，如：房源新增 · 1-2334上）",
            "{body}": "房源通知原始正文（操作人、时间、变更内容）",
        },
        "todo": {
            "{title}": "待办提醒原始标题（App 上报的标题）",
            "{body}": "待办提醒原始正文（App 上报的提醒内容）",
        },
        "business": {
            "{title}": "经营提醒原始标题（App 上报的标题）",
            "{body}": "经营提醒原始正文（房号、金额、到期日等 App 原文）",
        },
    }
    HOUSE_OPS_PLACEHOLDER_DOCS = {
        "{title}": "服务器运维告警原始标题（如：磁盘空间不足）",
        "{body}": "服务器运维告警原始正文（告警项、当前值和处理提示）",
    }
    # 房源推送模板：把房源的每个字段都拆成独立占位符，方便后台自己排版。
    # 中文键是后台展示的主键；同时兼容 roomKey/roomNo/... 等英文键，老模板不受影响。
    HOUSE_FIELD_PLACEHOLDERS = (
        "{房号}", "{房号不含座号}", "{座}", "{房东}", "{户型}",
        "{租金}", "{密码}", "{备注}", "{状态}",
        "{操作人}", "{操作时间}", "{操作类型}",
    )
    HOUSE_PLACEHOLDER_DOCS = {
        "{title}": "房源通知原始标题（含房号，如：房源新增 · 1-2334上）",
        "{body}": "房源通知原始正文（操作人、时间、变更内容）",
        "{time}": "本次发送时间，格式：12-02 19:38",
        "{房号}": "完整房号，含座号，如：1-2334上",
        "{房号不含座号}": "房号本身，不含座号，如：2334上",
        "{座}": "所在座，如：1座",
        "{房东}": "房东姓名，如：康",
        "{户型}": "户型，如：单间 / 户型复式",
        "{租金}": "月租金数字，不带“元”，如：1100",
        "{密码}": "门锁密码；没填时为空",
        "{备注}": "房源备注；没有时为空",
        "{状态}": "房源状态中文：待租 / 已租",
        "{操作人}": "本次操作人，如：涛(iPhone)",
        "{操作时间}": "本次操作时间，格式：2026-12-02 19:38",
        "{操作类型}": "新增房源 / 编辑保存 / 修改房号 / 删除房源",
        "{变更详情}": "字段变更摘要，如：租金 1000→1100；新增媒体 2 项",
        "{新增媒体}": "本次新增媒体总数（数字）",
        "{删除媒体}": "本次删除媒体总数（数字）",
        "{新增图片}": "本次新增图片数量（数字）",
        "{新增视频}": "本次新增视频数量（数字）",
        "{删除图片}": "本次删除图片数量（数字）",
        "{删除视频}": "本次删除视频数量（数字）",
        "{原房号}": "改号前的完整房号",
        "{新房号}": "改号后的完整房号",
    }
    HOUSE_EDIT_PLACEHOLDERS = HOUSE_FIELD_PLACEHOLDERS + (
        "{变更详情}", "{新增媒体}", "{删除媒体}",
        "{新增图片}", "{新增视频}", "{删除图片}", "{删除视频}",
    )
    HOUSE_RENAME_PLACEHOLDERS = HOUSE_FIELD_PLACEHOLDERS + (
        "{原房号}", "{新房号}", "{变更详情}",
    )
    METER_PLACEHOLDER_DOCS = {
        "{label}": "电表显示名：优先用 App 备注的房号，没备注时按户号推导（兼容旧模板）",
        "{room}": "房号：{label} 的显式别名，推荐用这个；识别失败也不会回退成户号",
        "{remain}": "本次查询到的剩余电量（度）",
        "{threshold}": "App 设置里的低电量提醒阈值（度）",
        "{uid}": "电表户号（平台户号，不是房源房号；要房号请用 {room}）",
    }

    # 后台每个板块可编辑的推送事件（固定清单，不依赖历史事件是否出现过）。
    ADMIN_EVENT_CATALOG: tuple[dict[str, Any], ...] = (
        # 服务器备份的标题/正文在后台「定向推送 → 服务器数据备份通知」单独编辑，
        # 这里不重复放，避免两套模板叠加。
        {"module": "system", "name": "通道", "events": (
            {"event": "test", "name": "通道测试"},
            {"event": "admin_custom", "name": "管理员通知"},
        )},
        {"module": "meter", "name": "电表", "events": (
            {"event": "low", "name": "低电量",
             "placeholders": ("{label}", "{room}", "{remain}", "{threshold}", "{uid}"),
             "placeholderDocs": METER_PLACEHOLDER_DOCS},
            {"event": "off", "name": "拉闸",
             "placeholders": ("{label}", "{room}", "{remain}", "{threshold}", "{uid}"),
             "placeholderDocs": METER_PLACEHOLDER_DOCS},
            {"event": "recover", "name": "恢复合闸",
             "placeholders": ("{label}", "{room}", "{uid}"),
             "placeholderDocs": METER_PLACEHOLDER_DOCS},
            {"event": "monitor", "name": "监控异常/恢复", "placeholders": ("{body}",)},
            {"event": "summary", "name": "启动汇总", "placeholders": ("{body}",)},
        )},
        {"module": "house", "name": "房源", "events": (
            {"event": "新增房源", "name": "新增房源",
             "placeholders": HOUSE_FIELD_PLACEHOLDERS,
             "placeholderDocs": HOUSE_PLACEHOLDER_DOCS},
            {"event": "编辑保存", "name": "编辑保存",
             "placeholders": HOUSE_EDIT_PLACEHOLDERS,
             "placeholderDocs": HOUSE_PLACEHOLDER_DOCS},
            {"event": "修改房号", "name": "修改房号",
             "placeholders": HOUSE_RENAME_PLACEHOLDERS,
             "placeholderDocs": HOUSE_PLACEHOLDER_DOCS},
            {"event": "删除房源", "name": "删除房源",
             "placeholders": HOUSE_FIELD_PLACEHOLDERS + ("{变更详情}",),
             "placeholderDocs": HOUSE_PLACEHOLDER_DOCS},
            {"event": "ops", "name": "服务器运维告警",
             "placeholderDocs": HOUSE_OPS_PLACEHOLDER_DOCS},
        )},
        {"module": "todo", "name": "待办事项", "events": (
            {"event": "reminder", "name": "待办提醒"},
        )},
        {"module": "business", "name": "经营", "events": (
            {"event": "rent", "name": "收租提醒"},
            {"event": "expiry", "name": "租期到期"},
            {"event": "payout", "name": "包租付租"},
        )},
    )

    def _admin_push(self, doc: dict[str, Any] | None = None) -> dict[str, Any]:
        d = doc if isinstance(doc, dict) else self.store.doc()
        raw = d.get("adminPush") if isinstance(d.get("adminPush"), dict) else {}
        legacy = raw.get("templates") if isinstance(raw.get("templates"), dict) else {}
        channels_raw = raw.get("channels") if isinstance(raw.get("channels"), dict) else {}

        def _clean_tpls(src: Any) -> dict[str, dict[str, Any]]:
            if not isinstance(src, dict):
                return {}
            return {str(k): v for k, v in src.items() if isinstance(v, dict)}

        bark = _clean_tpls(channels_raw.get("bark"))
        if not bark:
            # b41~b44 存的是单套 templates，迁移成 Bark 通道，微信通道默认留空。
            bark = _clean_tpls(legacy)
        wechat = _clean_tpls(channels_raw.get("wechat"))
        wecom_tpls = _clean_tpls(channels_raw.get("wecom"))
        wecom_raw = raw.get("wecom") if isinstance(raw.get("wecom"), dict) else {}
        backup = raw.get("backupNotify") if isinstance(raw.get("backupNotify"), dict) else {}
        raw_tokens = backup.get("userTokens") if isinstance(backup.get("userTokens"), list) else []
        tokens: list[str] = []
        for t in raw_tokens:
            s = str(t or "").strip()
            if s and s not in tokens:
                tokens.append(s)
        return {
            "channels": {"bark": bark, "wechat": wechat, "wecom": wecom_tpls},
            "wecom": {
                "enabled": wecom_raw.get("enabled") is True,
                "relayUrl": str(wecom_raw.get("relayUrl")
                                or os.environ.get("WECOM_RELAY_URL")
                                or DEFAULT_WECOM_RELAY).rstrip("/"),
                "followQrUrl": str(wecom_raw.get("followQrUrl") or "")[:600],
                "followQrData": str(wecom_raw.get("followQrData") or ""),
                "followQrUpdatedAt": str(wecom_raw.get("followQrUpdatedAt") or ""),
            },
            # 兼容旧后台页面/旧接口读取；b62 起 Bark 只保留自定义图标，不再分组。
            "templates": bark,
            "icon": str(raw.get("icon") or ""),
            "backupNotify": {
                "enabled": bool(backup.get("enabled")),
                "userTokens": tokens[:50],
                "title": str(backup.get("title") or "服务器数据备份完成")[:120],
                "body": str(backup.get("body")
                            or "备份文件：{file}\n房屋 {houses} 套｜账本 {ledger} 条｜媒体 {media} 个\n时间：{time}")[:1000],
            },
        }

    @staticmethod
    def _template_keys(module: str, event_type: str) -> list[str]:
        """事件模板可用的精确/归类 key。

        经营提醒与待办的事件类型带唯一提醒 ID（如 business_biz-rent-20261129-xxx），
        不能让后台为每一条提醒建模板，所以同时提供稳定的归类 key：
        business:rent / business:expiry / business:payout / todo:reminder。
        """
        keys = [f"{module}:{event_type}"]
        if module == "business":
            for prefix, alias in (("business_biz-rent", "business:rent"),
                                  ("business_biz-expiry", "business:expiry"),
                                  ("business_biz-payout", "business:payout")):
                if event_type.startswith(prefix):
                    keys.append(alias)
        if module == "todo":
            keys.append("todo:reminder")
        if module == "house":
            for label in ("新增房源", "编辑保存", "修改房号", "删除房源"):
                if event_type == label:
                    keys.append(f"house:{label}")
            # 纯媒体动作沿用「编辑保存」模板，后台只需维护一套房源编辑文案；
            # 同时保留精确 action 供默认正文/账本区分图片和视频。
            if event_type in ("新增媒体", "新增图片", "新增视频",
                              "删除媒体", "删除图片", "删除视频", "修改媒体"):
                keys.append("house:编辑保存")
        if module == "house" and event_type.startswith("ops_"):
            keys.append("house:ops")
        return keys

    def _matched_template_key(self, channel: str, module: str,
                              event_type: str) -> str:
        """返回本次实际命中的自定义模板 key；没配模板时返回空串。"""
        channel = channel if channel in self.ADMIN_CHANNELS else "bark"
        channel_tpls = self._admin_push()["channels"].get(channel) or {}
        for key in self._template_keys(module, event_type):
            tpl = channel_tpls.get(key)
            if not isinstance(tpl, dict):
                continue
            if any(str(tpl.get(field) or "").strip()
                   for field in ("title", "body", "subtitle")):
                return key
        return ""

    @staticmethod
    def _house_template_vars(data: dict[str, Any] | None) -> dict[str, str]:
        """把房源事件里的字段拍平成模板变量，供后台逐字段排版。"""
        payload = data if isinstance(data, dict) else {}
        fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}

        def s(value: Any) -> str:
            return "" if value is None else str(value)

        room_key = s(payload.get("roomKey") or fields.get("roomKey"))
        room_no = s(fields.get("roomNo") or payload.get("roomNo"))
        tower = s(fields.get("tower") if fields.get("tower") is not None else payload.get("tower"))
        status = s(fields.get("status") or payload.get("status"))
        status_label = {"available": "待租", "rented": "已租"}.get(status, status)
        operator = s(payload.get("operator"))
        event_time = s(payload.get("eventTime"))
        action = s(payload.get("action"))
        change = s(payload.get("changeSummary"))
        if not change and isinstance(payload.get("fieldChanges"), list):
            labels = {"roomNo": "房号", "tower": "座", "landlord": "房东",
                      "layout": "户型", "price": "租金", "password": "密码",
                      "remark": "备注", "status": "状态", "roomKey": "房号"}
            parts = []
            for item in payload["fieldChanges"]:
                if not isinstance(item, dict):
                    continue
                key = s(item.get("field"))
                parts.append(f"{labels.get(key, key)} {s(item.get('oldValue'))}→"
                             f"{s(item.get('newValue'))}")
            change = "；".join(parts)
        media = payload.get("mediaChanged") if isinstance(payload.get("mediaChanged"), dict) else {}
        added = s(payload.get("mediaAdded") if payload.get("mediaAdded") is not None
                  else media.get("added") or 0)
        removed = s(payload.get("mediaRemoved") if payload.get("mediaRemoved") is not None
                    else media.get("removed") or 0)
        added_images = s(payload.get("mediaAddedImages")
                         if payload.get("mediaAddedImages") is not None
                         else media.get("addedImages") or 0)
        added_videos = s(payload.get("mediaAddedVideos")
                         if payload.get("mediaAddedVideos") is not None
                         else media.get("addedVideos") or 0)
        removed_images = s(payload.get("mediaRemovedImages")
                           if payload.get("mediaRemovedImages") is not None
                           else media.get("removedImages") or 0)
        removed_videos = s(payload.get("mediaRemovedVideos")
                           if payload.get("mediaRemovedVideos") is not None
                           else media.get("removedVideos") or 0)
        old_key = s(payload.get("oldRoomKey") or payload.get("renamedFrom"))
        new_key = s(payload.get("newRoomKey") or payload.get("renamedTo"))
        return {
            "roomKey": room_key, "房号": room_key,
            "roomNo": room_no, "房号不含座号": room_no,
            "tower": tower, "座": f"{tower}座" if tower else "",
            "landlord": s(fields.get("landlord")), "房东": s(fields.get("landlord")),
            "layout": s(fields.get("layout")), "户型": s(fields.get("layout")),
            "price": s(fields.get("price")), "租金": s(fields.get("price")),
            "password": s(fields.get("password")), "密码": s(fields.get("password")),
            "remark": s(fields.get("remark")), "备注": s(fields.get("remark")),
            "status": status, "状态": status_label,
            "operator": operator, "操作人": operator,
            "eventTime": event_time, "操作时间": event_time,
            "action": action, "操作类型": action,
            "changeSummary": change, "变更详情": change,
            "mediaAdded": added, "新增媒体": added,
            "mediaRemoved": removed, "删除媒体": removed,
            "mediaAddedImages": added_images, "新增图片": added_images,
            "mediaAddedVideos": added_videos, "新增视频": added_videos,
            "mediaRemovedImages": removed_images, "删除图片": removed_images,
            "mediaRemovedVideos": removed_videos, "删除视频": removed_videos,
            "oldRoomKey": old_key, "原房号": old_key,
            "newRoomKey": new_key, "新房号": new_key,
        }

    def _customize(self, channel: str, module: str, event_type: str, title: str, body: str,
                   subtitle: str = "", data: dict[str, Any] | None = None
                   ) -> tuple[str, str, str, str, str]:
        """按通道渲染文案并返回 title/body/subtitle/group/icon。

        b45：Bark 与微信公众号各用一套模板，互不覆盖；没配的通道保持原始文案。
        分组与图标只用于 Bark。
        """
        doc = self.store.doc()
        settings = self._admin_push(doc)
        channel = channel if channel in self.ADMIN_CHANNELS else "bark"
        channel_tpls = settings["channels"].get(channel) or {}
        bark_tpls = settings["channels"].get("bark") or {}
        template_key = ""
        tpl = None
        for key in self._template_keys(module, event_type):
            candidate = channel_tpls.get(key)
            if isinstance(candidate, dict):
                tpl = candidate
                template_key = key
                break
        if tpl is None:
            template_key = f"{module}:{event_type}"
        vars_map: dict[str, Any] = {"title": title, "body": body, "module": module,
                                    "event": event_type, "time": time_string()}
        if isinstance(data, dict):
            for key, val in data.items():
                if key not in vars_map and isinstance(val, (str, int, float, bool)):
                    vars_map[key] = str(val)
            if module == "house":
                vars_map.update(self._house_template_vars(data))
        if isinstance(tpl, dict):
            tpl_title = str(tpl.get("title") or "").strip()
            tpl_body = str(tpl.get("body") or "").strip()
            tpl_sub = str(tpl.get("subtitle") or "").strip()
            if tpl_title:
                title = render_text(tpl_title, vars_map)[:120] or title
            if tpl_body:
                body = render_text(tpl_body, vars_map)[:1000] or body
            subtitle = render_text(tpl_sub, vars_map)[:120] if tpl_sub else ""
        # b62：Bark 不再分组，只保留全局自定义图标；group 传空字符串给 Bark 客户端。
        icon = str(settings.get("icon") or "")
        return title, body, subtitle, "", icon

    def _wechat_text(self, module: str, event_type: str, title: str, body: str,
                     data: dict[str, Any] | None = None) -> tuple[str, str]:
        wx_title, wx_body, _, _, _ = self._customize(
            "wechat", module, event_type, title, body, "", data)
        return wx_title, wx_body

    def _admin_placeholder_docs(self, module: str, item: dict[str, Any]) -> dict[str, str]:
        """合并通用、板块和事件级占位符说明；事件级同名说明优先。"""
        docs = dict(self.ADMIN_PLACEHOLDER_DOCS)
        docs.update(self.ADMIN_MODULE_PLACEHOLDER_DOCS.get(str(module), {}))
        extra = item.get("placeholderDocs")
        if isinstance(extra, dict):
            for key, desc in extra.items():
                docs[str(key)] = str(desc)
        return docs

    def admin_catalog(self) -> dict[str, Any]:
        """后台可编辑事件清单：按板块返回固定事件 + 自定义文案 + 占位符。"""
        doc = self.store.doc()
        settings = self._admin_push(doc)
        seen: dict[str, dict[str, str]] = {}
        for user in doc.get("users", {}).values():
            if not isinstance(user, dict):
                continue
            for ev in user.get("events", []):
                if not isinstance(ev, dict):
                    continue
                mod, typ = str(ev.get("module") or ""), str(ev.get("type") or "")
                if mod and typ:
                    seen.setdefault(f"{mod}:{typ}", {"module": mod, "event": typ})
        modules: list[dict[str, Any]] = []
        known: set[str] = set()
        for group in self.ADMIN_EVENT_CATALOG:
            events = []
            for item in group["events"]:
                event = item["event"]
                key = f"{group['module']}:{event}"
                known.add(key)
                placeholders = ["{title}", "{body}", "{time}"]
                for extra in item.get("placeholders", ()):
                    if extra not in placeholders:
                        placeholders.append(extra)
                doc_map = self._admin_placeholder_docs(group["module"], item)
                channels = {}
                for channel in self.ADMIN_CHANNELS:
                    tpl = (settings["channels"].get(channel) or {}).get(key) or {}
                    channels[channel] = {"title": str(tpl.get("title") or ""),
                                         "body": str(tpl.get("body") or "")}
                events.append({"key": key, "event": event, "name": item["name"],
                               "placeholders": placeholders,
                               "placeholderDocs": [
                                   {"key": ph, "desc": doc_map.get(ph, "该占位符暂无说明")}
                                   for ph in placeholders
                               ],
                               "defaultTitle": "{title}", "defaultBody": "{body}",
                               "channels": channels})
            modules.append({"module": group["module"], "name": group["name"],
                            "events": events})
        # 历史里出现过但不在固定清单的事件（如房源 ops_xxx）：挂到对应板块末尾，避免无法编辑。
        names = {g["module"]: g["name"] for g in self.ADMIN_EVENT_CATALOG}
        extra_by_module: dict[str, list[dict[str, Any]]] = {}
        for key, meta in seen.items():
            if key in known:
                continue
            mod = meta["module"]
            extra_ph = ["{title}", "{body}", "{time}"]
            extra_item = ({"placeholderDocs": self.HOUSE_OPS_PLACEHOLDER_DOCS}
                          if meta["event"].startswith("ops") else {})
            doc_map = self._admin_placeholder_docs(mod, extra_item)
            extra_by_module.setdefault(mod, []).append({
                "key": key, "event": meta["event"], "name": meta["event"],
                "placeholders": extra_ph,
                "placeholderDocs": [
                    {"key": ph, "desc": doc_map.get(ph, "该占位符暂无说明")}
                    for ph in extra_ph
                ],
                "defaultTitle": "{title}", "defaultBody": "{body}",
                "channels": {ch: {"title": str(((settings["channels"].get(ch) or {}).get(key) or {}).get("title") or ""),
                                  "body": str(((settings["channels"].get(ch) or {}).get(key) or {}).get("body") or "")}
                             for ch in self.ADMIN_CHANNELS},
            })
        for mod, items in extra_by_module.items():
            target = next((m for m in modules if m["module"] == mod), None)
            if target is None:
                target = {"module": mod, "name": names.get(mod, mod), "events": []}
                modules.append(target)
            target["events"].extend(items)
        # 关注码图片单独走 /api/notify/wecom/qr；后台 settings 只回元信息，
        # 否则每次打开后台都要把几 MB 的 base64 图片读一遍。
        settings_view = dict(settings)
        wecom_view = dict(settings.get("wecom") or {})
        wecom_view.pop("followQrData", None)
        settings_view["wecom"] = wecom_view
        return {"ok": True, "settings": settings_view, "modules": modules}

    def set_admin_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {"ok": False, "error": "bad_request"}
        with self.store.lock:
            d = self.store.doc()
            old = self._admin_push(d)
            channels_in = payload.get("channels") if isinstance(payload.get("channels"), dict) else {}
            # 兼容旧后台：只传 templates 时按 Bark 通道处理
            if not channels_in and isinstance(payload.get("templates"), dict):
                channels_in = {"bark": payload.get("templates")}
            for channel in self.ADMIN_CHANNELS:
                src = channels_in.get(channel)
                if not isinstance(src, dict):
                    continue
                current = dict(old["channels"].get(channel) or {})
                for key, tpl in src.items():
                    key = str(key)[:80]
                    if not isinstance(tpl, dict):
                        continue
                    clean = {"title": str(tpl.get("title") or "")[:120],
                             "body": str(tpl.get("body") or "")[:1000],
                             "subtitle": str(tpl.get("subtitle") or "")[:120],
                             "group": str(tpl.get("group") or "")[:60]}
                    if not any(clean[k] for k in ("title", "body", "subtitle")):
                        # 三个都清空 = 恢复默认，不再占着 key
                        current.pop(key, None)
                    else:
                        current[key] = clean
                old["channels"][channel] = current
            wecom_in = payload.get("wecom")
            if isinstance(wecom_in, dict):
                current_wecom = dict(old.get("wecom") or {})
                if "enabled" in wecom_in:
                    current_wecom["enabled"] = bool(wecom_in.get("enabled"))
                if "relayUrl" in wecom_in:
                    relay = str(wecom_in.get("relayUrl") or "").strip()[:300]
                    if relay.startswith("http://") or relay.startswith("https://"):
                        current_wecom["relayUrl"] = relay.rstrip("/")
                if "followQrUrl" in wecom_in:
                    current_wecom["followQrUrl"] = str(wecom_in.get("followQrUrl") or "").strip()[:600]
                if "followQrData" in wecom_in:
                    qr_data = str(wecom_in.get("followQrData") or "")
                    if not qr_data or (qr_data.startswith("data:image/") and len(qr_data) <= 3_000_000):
                        current_wecom["followQrData"] = qr_data
                if "followQrUpdatedAt" in wecom_in:
                    current_wecom["followQrUpdatedAt"] = str(wecom_in.get("followQrUpdatedAt") or "")[:40]
                old["wecom"] = current_wecom
            if "icon" in payload:
                old["icon"] = str(payload.get("icon") or "")[:300]
            # 兼容旧字段：把 Bark 模板同步回扁平 templates
            old["templates"] = dict(old["channels"].get("bark") or {})
            d["adminPush"] = old
            self.store.save(d)
        return {"ok": True, "settings": self._admin_push()}
    def send_admin_custom(self, user_token: str, device_ids: list[str] | None,
                          title: str, body: str,
                          channels: list[str] | None = None) -> dict[str, Any]:
        title = str(title or "").strip()[:120] or "管理员通知"
        body = str(body or "").strip()[:1000]
        return self.dispatch(user_token, "system", "admin_custom", title, body,
                             data={"admin": True}, device_ids=device_ids,
                             channels=channels)

    # ---- b42：服务器备份完成通知（按用户在后台选定接收人）----
    def backup_notify_settings(self) -> dict[str, Any]:
        return {"ok": True, "settings": self._admin_push().get("backupNotify")}

    def set_backup_notify_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {"ok": False, "error": "bad_request"}
        with self.store.lock:
            d = self.store.doc()
            old = self._admin_push(d)
            current = dict(old.get("backupNotify") or {})
            if "enabled" in payload:
                current["enabled"] = bool(payload.get("enabled"))
            if isinstance(payload.get("userTokens"), list):
                current["userTokens"] = [str(x) for x in payload.get("userTokens")][:50]
            if "title" in payload:
                current["title"] = str(payload.get("title") or "")[:120]
            if "body" in payload:
                current["body"] = str(payload.get("body") or "")[:1000]
            old["backupNotify"] = current
            d["adminPush"] = old
            self.store.save(d)
        return {"ok": True, "settings": self._admin_push().get("backupNotify")}

    def admin_tokens(self) -> list[str]:
        """后台测试推送的唯一合法接收人：推送中心里 role=admin 的用户。"""
        doc = self.store.doc()
        users = doc.get("users") if isinstance(doc.get("users"), dict) else {}
        return [str(token) for token, user in users.items()
                if isinstance(user, dict) and str(user.get("role") or "normal") == "admin"]

    def send_backup_notice(self, item: dict[str, Any], test: bool = False,
                           tokens_override: list[str] | None = None) -> dict[str, Any]:
        """按后台配置给选中的用户名下发“服务器备份完成”。

        手动备份、每日 03:00 自动备份都会调用；未启用/未选人时不发，绝不群发。
        测试（test=True）只发管理员，且忽略“备份通知是否启用”和勾选名单。
        返回逐用户结果，后台可直接展示。
        """
        settings = self._admin_push().get("backupNotify") or {}
        if test:
            tokens = [str(t) for t in (tokens_override or self.admin_tokens()) if str(t)]
            if not tokens:
                return {"ok": False, "reason": "no_admin", "sent": 0, "total": 0,
                        "results": [], "message": "推送中心还没有 role=admin 的用户"}
        else:
            if not settings.get("enabled"):
                return {"ok": False, "reason": "disabled", "sent": 0, "total": 0, "results": []}
            tokens = [str(t) for t in (settings.get("userTokens") or []) if str(t)]
            if not tokens:
                return {"ok": False, "reason": "no_recipient", "sent": 0, "total": 0, "results": []}
        doc = self.store.doc()
        users = doc.get("users") if isinstance(doc.get("users"), dict) else {}
        valid = [t for t in tokens if isinstance(users.get(t), dict)]
        if not valid:
            return {"ok": False, "reason": "unknown_user", "sent": 0, "total": 0, "results": []}
        name = str((item or {}).get("name") or "")
        size = int((item or {}).get("sizeBytes") or (item or {}).get("size") or 0)
        size_text = f"{size / 1048576:.2f} MB" if size >= 1048576 else f"{size / 1024:.0f} KB"
        stats = (item or {}).get("stats") if isinstance((item or {}).get("stats"), dict) else {}
        vars_map = {
            "file": name or "（未知文件）",
            "size": size_text if size else "—",
            "houses": str(stats.get("houses", "—")),
            "ledger": str(stats.get("ledger_events", "—")),
            "media": str(stats.get("media_refs", "—")),
            "rows": str(stats.get("rows", "—")),
            "time": time_string(),
            "mode": "测试" if test else ("自动" if (item or {}).get("auto") else "手动"),
        }
        title = render_text(str(settings.get("title") or ""), vars_map)[:120]
        body = render_text(str(settings.get("body") or ""), vars_map)[:1000]
        if test:
            title = ("【测试】" + title)[:120]
        results: list[dict[str, Any]] = []
        sent = 0
        for token in valid:
            try:
                res = self.dispatch(token, "system", "backup", title, body,
                                    data={"backup": name, "test": bool(test)})
            except Exception as e:  # 单个用户失败不影响其他接收人
                res = {"ok": False, "reason": "exception", "error": str(e)}
            results.append({"token": token[:8] + "…", "ok": bool(res.get("ok")),
                            "sent": int(res.get("sent") or 0),
                            "reason": str(res.get("reason") or "")})
            if res.get("ok"):
                sent += 1
        return {"ok": sent > 0, "sent": sent, "total": len(valid),
                "title": title, "body": body, "results": results}

    def broadcast(self, module: str, event_type: str, title: str, body: str,
                  exclude_device_id: str = "", data: dict[str, Any] | None = None,
                  level: str | None = None, subtitle: str = "",
                  exclude_source_device_id: str = "",
                  idem_key: str | None = None) -> dict[str, Any]:
        """房源板块广播：投给所有 enabled、模块未禁用、有设备的用户名下设备；
        exclude_device_id 为发起本次修改的设备，exclude_source_device_id 为 App 的本机安装标识；
        两者任一命中都跳过该设备（本机走本地通知，其他设备走 Bark）。
        改一条推一条，不做合并。"""
        module = str(module or "house")[:32]
        event_type = str(event_type or "change")[:32]
        title = str(title or "通知")[:120]
        body = str(body or "")[:1000]

        # b45：微信与 Bark 各用一套后台模板，微信先按原始文案渲染，避免套用 Bark 定制。
        wx_title, wx_body = self._wechat_text(module, event_type, title, body, data)
        title, body, subtitle, group, icon = self._customize(
            "bark", module, event_type, title, body, subtitle, data)
        # 阶段 A：锁内收集每个用户的投递设备快照（跨用户）
        targets: list[tuple[str, dict, list, bool, bool]] = []
        with self.store.lock:
            doc = self.store.doc()
            wecom_global = self._admin_push(doc).get("wecom") or {}
            # 房源编辑方本机保持原有“不重复响”：企微是用户级通道，
            # 用发起设备找到归属用户后跳过该用户的企微，避免自己再收一条。
            ex_dev = str(exclude_device_id or "").strip()
            ex_src = str(exclude_source_device_id or "").strip()
            excluded_users: set[str] = set()
            if ex_dev or ex_src:
                for _token, _user in doc["users"].items():
                    if not isinstance(_user, dict):
                        continue
                    for _d in _user.get("devices", []):
                        if not isinstance(_d, dict):
                            continue
                        if ((ex_dev and str(_d.get("device_id") or "") == ex_dev)
                                or (ex_src and str(_d.get("source_device_id") or "") == ex_src)):
                            excluded_users.add(str(_token))
                            break
            for user_token, user in doc["users"].items():
                if not isinstance(user, dict):
                    continue
                # 板块准入优先：如房源板块 house_access=False，即使推送中心开着也不发。
                if not self._module_access_allowed(user_token, module):
                    continue
                prefs = user.get("prefs") if isinstance(user.get("prefs"), dict) else {}
                if prefs.get("pushEnabled", True) is False:
                    self._suppressed_locked(doc, user, module, event_type, title, body, data,
                                            "push_disabled")
                    continue
                bark_global_on = prefs.get("enabled", True) is not False
                bark_on, wechat_on = self._module_channels(user, module)
                bark_ready = bark_global_on and bark_on
                wecom_ready = (self._wecom_ready(user, module, wecom_global)
                               and user_token not in excluded_users)
                # 幂等：同一 outbox 事件已经投递成功过（进程崩溃在 mark_outbox 前），
                # 下一轮直接跳过该用户，不再重复响铃。失败/部分失败仍允许重试。
                if idem_key:
                    duplicated = any(
                        isinstance(ev, dict) and ev.get("idem_key") == idem_key
                        and ev.get("status") in ("sent", "partial", "wechat", "wecom")
                        for ev in (user.get("events") or []))
                    if duplicated:
                        continue
                # b64：微信/企微都是独立副本，Bark 关掉或无设备时仍可单独触达。
                wechat_ready = wechat_on and self._wechat_ready(user)
                if not bark_ready and not wechat_ready and not wecom_ready:
                    reason = "user_disabled" if not bark_global_on else "module_disabled"
                    self._suppressed_locked(doc, user, module, event_type, title, body, data,
                                            reason)
                    continue
                # Bark 模块关了就只发微信/企微；不要让副本把 Bark 又带起来。
                devices = [] if not bark_ready else [d for d in user.get("devices", [])
                           if self.device_allows(d, module)
                           and (not ex_dev or str(d.get("device_id") or "") != ex_dev)
                           and (not ex_src or str(d.get("source_device_id") or "") != ex_src)]
                if not devices and not wecom_ready and not wechat_ready:
                    self._suppressed_locked(doc, user, module, event_type, title, body, data,
                                            "no_device")
                    continue
                event = {
                    "id": "ev_" + secrets.token_hex(8), "ts": now_ts(), "at": iso_now(),
                    "module": module, "type": event_type, "title": title, "body": body,
                    "data": data if isinstance(data, dict) else {},
                    "idem_key": idem_key or "",
                    "status": "pending", "sent": 0, "total": len(devices), "results": [],
                }
                user.setdefault("events", []).append(event)
                self._trim_events(user)
                snap = [(event["id"], str(d.get("device_id")), str(d.get("bark_key")),
                         str(d.get("name") or "")) for d in devices]
                targets.append((user_token, event, snap, wechat_ready, wecom_ready))
            self.store.save(doc)

        # 阶段 B：锁外逐用户逐设备投递
        base = self.bark_base()
        timeout = float(self._cfg("bark_timeout_seconds") or HTTP_TIMEOUT)
        total_sent = total_dev = 0
        reach_users = wechat_users = wecom_users = 0
        for user_token, event, snap, wechat_ready, wecom_ready in targets:
            results, updates = [], []
            sent = 0
            for _, device_id, key, name in snap:
                payload = {"device_key": key, "title": title, "body": body,
                           "group": group, "isArchive": 1}
                if icon: payload["icon"] = icon
                if subtitle:
                    payload["subtitle"] = subtitle[:120]
                if level:
                    payload["level"] = level
                ok, status, resp = self._sender(base, key, payload, timeout)
                err = "" if ok else str((resp or {}).get("error") or (resp or {}).get("message")
                                        or f"Bark 返回状态 {status}")[:200]
                if ok:
                    sent += 1
                results.append({"deviceId": device_id, "name": name,
                                "keyMasked": mask_key(key), "ok": bool(ok),
                                "status": int(status or 0), "error": err, "at": iso_now()})
                updates.append((device_id, bool(ok), err))
                time.sleep(float(self._cfg("device_interval_seconds") or 0.15))
            wx: dict[str, Any] = {}
            if wechat_ready:
                try:
                    wx = self.wechat_deliver(user_token, wx_title, wx_body)
                except Exception as exc:
                    wx = {"ok": False, "error": str(exc)[:120]}
                    log.exception("微信推送补发失败")
            wecom: dict[str, Any] = {}
            if wecom_ready:
                try:
                    wecom = self.wecom_deliver(user_token, module, event_type, title, body, data)
                except Exception as exc:
                    wecom = {"ok": False, "configured": True, "error": str(exc)[:120]}
                    log.exception("企业微信推送失败")
            # 阶段 C：写回该用户事件结果
            with self.store.lock:
                d = self.store.doc()
                u = d["users"].get(user_token)
                if isinstance(u, dict):
                    for dev in u.get("devices", []):
                        for device_id, ok, err in updates:
                            if dev.get("device_id") == device_id:
                                if ok:
                                    dev["last_ok_at"] = now_ts()
                                    dev["last_error"] = ""
                                else:
                                    dev["last_error"] = err
                    for ev in u.get("events", []):
                        if ev.get("id") == event["id"]:
                            ev["results"] = results
                            ev["sent"] = sent
                            ev["total"] = len(snap)
                            ev["wechat"] = wx
                            ev["wecom"] = wecom
                            if len(snap) == 0:
                                if wecom.get("ok"):
                                    ev["status"] = "wecom"
                                elif wx.get("ok"):
                                    ev["status"] = "wechat"
                                else:
                                    ev["status"] = "failed"
                            else:
                                ev["status"] = "sent" if sent == len(snap) else (
                                    "partial" if (sent > 0 or wecom.get("ok")) else "failed")
                            break
                    # b44 根因修复：这里重读过结果 doc（变量 d），旧代码却保存了阶段 A 的
                    # 旧 doc，导致事件 status/sent/results 和设备 last_ok_at 全被覆盖回 pending。
                    self.store.save(d)
            total_sent += sent
            total_dev += len(snap)
            if sent > 0 or wx.get("ok") or wecom.get("ok"):
                reach_users += 1
            if wx.get("ok"):
                wechat_users += 1
            if wecom.get("ok"):
                wecom_users += 1
        log.info("房源广播 %s/%s 投递 %d/%d，微信触达用户 %d，企微触达用户 %d，总触达用户 %d",
                 module, event_type, total_sent, total_dev, wechat_users, wecom_users, reach_users)
        # ok：所有实际 Bark 目标设备都成功；没有 Bark 目标时微信或企微任一成功也算触达。
        return {"ok": (total_dev > 0 and total_sent == total_dev)
                      or (total_dev == 0 and (wecom_users > 0 or wechat_users > 0)),
                "sent": total_sent, "total": total_dev, "users": len(targets),
                "reachUsers": reach_users, "wechatUsers": wechat_users,
                "wecomUsers": wecom_users,
                "wecomConfigured": any(bool(t[4]) for t in targets)}

    def dispatch(self, user_token: str, module: str, event_type: str, title: str, body: str,
                 data: dict[str, Any] | None = None, idem_key: str | None = None,
                 level: str | None = None, subtitle: str = "",
                 exclude_device_id: str = "",
                 exclude_source_device_id: str = "",
                 device_ids: list[str] | None = None,
                 channels: list[str] | None = None,
                 dedup: bool = True) -> dict[str, Any]:
        """业务模块统一入口：只按 user_token 投该用户名下设备，绝不跨用户群发。
        exclude_* 用于“只通知本账号其他设备”，例如本机刚改完房源时跳过本机 Bark。
        channels 为空表示三通道按各自开关独立投递（Bark 主通道，微信/企微副本）；
        显式传入时只投选中的通道，后台手动推送据此支持多选。"""
        module = str(module or "generic")[:32]
        event_type = str(event_type or "alert")[:32]
        title = str(title or "通知")[:120]
        body = str(body or "")[:1000]
        user_token = str(user_token or "")
        wx_title, wx_body = self._wechat_text(module, event_type, title, body, data)
        title, body, subtitle, group, icon = self._customize(
            "bark", module, event_type, title, body, subtitle, data)

        # 阶段 A：锁内校验/去重/建事件/取设备快照
        with self.store.lock:
            doc = self.store.doc()
            user = doc["users"].get(user_token)
            if not isinstance(user, dict):
                return {"ok": False, "reason": "unknown_user", "sent": 0, "total": 0}

            # 板块准入优先于推送中心的模块开关（如房源 house_access=False）
            if not self._module_access_allowed(user_token, module):
                return self._suppressed_locked(doc, user, module, event_type, title, body, data,
                                               "module_access_denied")

            prefs = user.get("prefs") if isinstance(user.get("prefs"), dict) else {}
            # 用户级推送权限优先：关闭后三通道全部停止，避免只关 Bark 但企微/微信仍发。
            if prefs.get("pushEnabled", True) is False:
                return self._suppressed_locked(doc, user, module, event_type, title, body, data,
                                               "push_disabled")
            # b62：prefs.enabled 只代表 Bark 总开关；微信、企微有各自总开关，
            # Bark 关掉后仍允许企微/显式选择的微信独立投递。
            bark_global_on = prefs.get("enabled", True) is not False
            bark_on, wechat_on = self._module_channels(user, module)
            requested = None if channels is None else {
                str(x).strip().lower() for x in channels if str(x).strip().lower() in CHANNEL_ORDER}
            if channels is not None and not requested:
                return {"ok": False, "reason": "channels_required", "sent": 0, "total": 0}
            want_bark = requested is None or "bark" in requested
            want_wechat = requested is None or "wechat" in requested
            want_wecom = requested is None or "wecom" in requested
            ex_dev = str(exclude_device_id or "").strip()
            ex_src = str(exclude_source_device_id or "").strip()
            wanted = {str(x) for x in (device_ids or [])}
            # 企微是用户级通道：带设备定向/本机排除时不再补发企微，避免同一账号重复响。
            excluded_for_wecom = bool(wanted)
            if not excluded_for_wecom and (ex_dev or ex_src):
                for d in user.get("devices", []):
                    if not isinstance(d, dict):
                        continue
                    if ((ex_dev and str(d.get("device_id") or "") == ex_dev)
                            or (ex_src and str(d.get("source_device_id") or "") == ex_src)):
                        excluded_for_wecom = True
                        break
            wecom_ready = (want_wecom and not excluded_for_wecom
                           and self._wecom_ready(user, module,
                                                 self._admin_push(doc).get("wecom") or {}))
            # b64：微信与企微都是独立副本通道。只要各自总开关、板块开关和渠道
            # 配置有效就发送，不再要求 Bark 总开关开启或有 Bark 设备。
            wechat_ready = want_wechat and wechat_on and self._wechat_ready(user)
            bark_ready = want_bark and bark_global_on and bark_on
            if not bark_ready and not wechat_ready and not wecom_ready:
                reason = "user_disabled" if not bark_global_on else "module_disabled"
                return self._suppressed_locked(doc, user, module, event_type, title, body, data,
                                               reason)
            devices = [] if not bark_ready else [d for d in user.get("devices", [])
                       if self.device_allows(d, module)
                       and (not ex_dev or str(d.get("device_id") or "") != ex_dev)
                       and (not ex_src or str(d.get("source_device_id") or "") != ex_src)
                       and (not wanted or str(d.get("device_id") or "") in wanted)]
            if not devices and not wecom_ready and not wechat_ready:
                return self._suppressed_locked(doc, user, module, event_type, title, body, data, "no_device")

            fp = self._fingerprint(user_token, module, event_type, title, body)
            ts_now = now_ts()
            if dedup:
                for ev in reversed(list(user.get("events", []))[-DEDUP_LOOKBACK:]):
                    if not isinstance(ev, dict):
                        continue
                    same_idem = bool(idem_key) and ev.get("idem_key") == idem_key
                    same_fp = (ev.get("fingerprint") == fp
                               and ts_now - float(ev.get("ts") or 0) < DEDUP_WINDOW_SEC)
                    if (same_idem or same_fp) and ev.get("status") in (
                            "sent", "partial", "ok", "wechat", "wecom", "pending"):
                        total = int(ev.get("total") or 0)
                        sent_n = int(ev.get("sent") or 0)
                        wecom_ok = bool((ev.get("wecom") or {}).get("ok"))
                        wechat_ok = bool((ev.get("wechat") or {}).get("ok"))
                        return {"ok": (ev.get("status") != "pending"
                                       and ((total > 0 and sent_n == total) or wecom_ok or wechat_ok)),
                                "dedup": True, "sent": sent_n, "total": total,
                                "event_id": ev.get("id")}

            event = {
                "id": "ev_" + secrets.token_hex(8), "ts": ts_now, "at": iso_now(),
                "module": module, "type": event_type, "title": title, "body": body,
                "data": data if isinstance(data, dict) else {},
                "fingerprint": fp, "idem_key": idem_key or fp,
                "status": "pending", "sent": 0, "total": len(devices), "results": [],
                "requestedChannels": sorted(requested) if requested is not None else [],
            }
            user.setdefault("events", []).append(event)
            self._trim_events(user)
            self.store.save(doc)
            event_id = event["id"]
            snapshot = [(str(d.get("device_id")), str(d.get("bark_key")), str(d.get("name") or ""))
                        for d in devices]

        # 阶段 B：锁外逐设备投递（避免慢 HTTP 阻塞注册/其他事件）
        base, timeout = self.bark_base(), float(self._cfg("bark_timeout_seconds") or HTTP_TIMEOUT)
        results: list[dict[str, Any]] = []
        updates: list[tuple[str, bool, str, float]] = []
        sent = 0
        for device_id, key, name in snapshot:
            payload: dict[str, Any] = {
                "device_key": key, "title": title, "body": body,
                "group": group, "isArchive": 1,
            }
            if icon: payload["icon"] = icon
            if subtitle:
                payload["subtitle"] = subtitle[:120]
            if level:
                payload["level"] = level
            try:
                ok, status, resp = self._sender(base, key, payload, timeout)
            except Exception as e:  # sender 约定不抛，这里再兜底
                ok, status, resp = False, 0, {"error": str(e)[:200]}
            err = "" if ok else str((resp or {}).get("error") or (resp or {}).get("message")
                                    or f"Bark 返回状态 {status}")[:200]
            if ok:
                sent += 1
            results.append({"deviceId": device_id, "name": name, "keyMasked": mask_key(key),
                            "ok": bool(ok), "status": int(status or 0), "error": err, "at": iso_now()})
            updates.append((device_id, bool(ok), err, now_ts()))
            interval = float(self._cfg("device_interval_seconds") or 0.15)
            if interval > 0 and device_id != snapshot[-1][0]:
                time.sleep(interval)
        total = len(snapshot)

        # b64：微信是独立副本通道，Bark 0 台也能单独成功；微信成功/失败
        # 不改变 Bark 设备结果，只影响事件整体触达状态。
        wx: dict[str, Any] = {}
        if wechat_ready:
            try:
                wx = self.wechat_deliver(user_token, wx_title, wx_body)
            except Exception as exc:
                wx = {"ok": False, "error": str(exc)[:120]}
        wecom: dict[str, Any] = {}
        if wecom_ready:
            try:
                wecom = self.wecom_deliver(user_token, module, event_type, title, body, data)
            except Exception as exc:
                wecom = {"ok": False, "configured": True, "error": str(exc)[:120]}

        # 阶段 C：锁内写回投递结果与设备最近状态
        with self.store.lock:
            doc = self.store.doc()
            u = doc["users"].get(user_token)
            if isinstance(u, dict):
                for d in u.get("devices", []):
                    for device_id, ok, err, ts in updates:
                        if d.get("device_id") == device_id:
                            d["last_ok_at"] = ts if ok else d.get("last_ok_at", 0)
                            d["last_error"] = "" if ok else err
                for ev in u.get("events", []):
                    if ev.get("id") == event_id:
                        ev["results"] = results
                        ev["sent"] = sent
                        ev["total"] = total
                        ev["wechat"] = wx
                        ev["wecom"] = wecom
                        wx_ok = bool(wx.get("ok"))
                        wc_ok = bool(wecom.get("ok"))
                        if total == 0:
                            if wx_ok and wc_ok:
                                ev["status"] = "sent"
                            elif wx_ok:
                                ev["status"] = "wechat"
                            elif wc_ok:
                                ev["status"] = "wecom"
                            else:
                                ev["status"] = "failed"
                        else:
                            ev["status"] = "sent" if sent == total else (
                                "partial" if (sent > 0 or wx_ok or wc_ok) else "failed")
                        break
                self._trim_events(u)
                self.store.save(doc)

        log.info("通知事件 %s/%s 投递 %d/%d，微信=%s，企微=%s：%s", module, event_type,
                 sent, total, wx.get("sent") if wx else 0,
                 1 if wecom.get("ok") else 0, title)
        # ok：Bark 目标全部成功；没有 Bark 目标时以企微成功作为已触达。
        bark_ok = total > 0 and sent == total
        wecom_ok = bool(wecom.get("ok"))
        wechat_ok = bool(wx.get("ok"))
        return {"ok": bark_ok or wechat_ok or (total == 0 and wecom_ok),
                "sent": sent, "total": total,
                "barkOk": bark_ok, "wechatOk": wechat_ok,
                "event_id": event_id, "results": results, "wechat": wx,
                "wecom": wecom, "wecomConfigured": bool(wecom.get("configured"))}

    # ---- b41：微信公众号推送（Server酱 / PushPlus / WxPusher / 喵提醒）----
    WECHAT_PROVIDERS = ("serverChan", "pushPlus", "wxPusher", "miao")

    @staticmethod
    def _wechat_provider_configured(provider: str, cfg: dict[str, Any]) -> bool:
        """微信公众号渠道是否具备真正发送所需的关键参数。"""
        if not isinstance(cfg, dict):
            return False
        if provider == "serverChan":
            return bool(str(cfg.get("sendKey") or "").strip())
        if provider == "pushPlus":
            return bool(str(cfg.get("token") or "").strip())
        if provider == "wxPusher":
            return bool(str(cfg.get("appToken") or "").strip())
        if provider == "miao":
            return bool(str(cfg.get("id") or "").strip())
        return False

    def get_wechat(self, user_token: str) -> dict[str, Any]:
        doc = self.store.doc()
        user = doc["users"].get(str(user_token or ""))
        if not isinstance(user, dict):
            return {"ok": False, "error": "unknown_user"}
        cfg = user.get("wechat") if isinstance(user.get("wechat"), dict) else {}
        providers = cfg.get("providers") if isinstance(cfg.get("providers"), dict) else {}
        clean = {}
        for key in self.WECHAT_PROVIDERS:
            p = providers.get(key) if isinstance(providers.get(key), dict) else {}
            clean[key] = {"enabled": bool(p.get("enabled")), **{
                k: str(v or "") for k, v in p.items() if k != "enabled"}}
        return {"ok": True, "enabled": bool(cfg.get("enabled")),
                "providers": clean,
                "lastOkAt": str(cfg.get("lastOkAt") or ""),
                "lastError": str(cfg.get("lastError") or "")[:300],
                "updatedAt": str(cfg.get("updatedAt") or "")}

    def clear_wechat(self, user_token: str) -> dict[str, Any]:
        """后台移除某用户的微信公众号接入（只清微信，不影响 Bark/企微）。"""
        with self.store.lock:
            doc = self.store.doc()
            user = doc["users"].get(str(user_token or ""))
            if not isinstance(user, dict):
                return {"ok": False, "error": "unknown_user"}
            user["wechat"] = {"enabled": False, "providers": {},
                              "lastOkAt": "", "lastError": "", "updatedAt": iso_now()}
            user["updated_at"] = iso_now()
            self.store.save(doc)
        return self.get_wechat(user_token)

    def set_wechat(self, user_token: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {"ok": False, "error": "bad_request"}
        with self.store.lock:
            doc = self.store.doc()
            user = doc["users"].get(str(user_token or ""))
            if not isinstance(user, dict):
                return {"ok": False, "error": "unknown_user"}
            old = user.get("wechat") if isinstance(user.get("wechat"), dict) else {}
            old_providers = old.get("providers") if isinstance(old.get("providers"), dict) else {}
            providers_in = payload.get("providers") if isinstance(payload.get("providers"), dict) else {}
            old_norm: dict[str, Any] = {}
            for key in self.WECHAT_PROVIDERS:
                prev = old_providers.get(key)
                if isinstance(prev, dict):
                    old_norm[key] = {"enabled": bool(prev.get("enabled")), **{
                        k: str(v or "")[:300] for k, v in prev.items() if k != "enabled"}}
            # 合并而不是覆盖：客户端只提交一个渠道时，其余已配渠道保持原样；
            # 渠道内只传 enabled 时也保留原来的 key/token，避免设置一个开关把凭据清空。
            providers: dict[str, Any] = {}
            for key in self.WECHAT_PROVIDERS:
                prev = old_providers.get(key) if isinstance(old_providers.get(key), dict) else {}
                if key in providers_in:
                    p = providers_in.get(key) if isinstance(providers_in.get(key), dict) else {}
                    if p.get("remove") is True:
                        continue
                    merged = dict(prev)
                    for k, v in p.items():
                        if k in ("remove",):
                            continue
                        if k == "enabled":
                            merged["enabled"] = bool(v)
                        else:
                            merged[k] = str(v or "")[:300]
                    providers[key] = {"enabled": bool(merged.get("enabled")), **{
                        k: str(v or "")[:300] for k, v in merged.items() if k != "enabled"}}
                elif prev:
                    providers[key] = {"enabled": bool(prev.get("enabled")), **{
                        k: str(v or "")[:300] for k, v in prev.items() if k != "enabled"}}
            enabled = payload.get("enabled")
            # 渠道参数发生变化后，旧的测试成功/失败状态不再可信，回到“待测试”。
            config_changed = providers != old_norm
            user["wechat"] = {
                "enabled": bool(old.get("enabled")) if enabled is None else bool(enabled),
                "providers": providers,
                "lastOkAt": "" if config_changed else str(old.get("lastOkAt") or ""),
                "lastError": "" if config_changed else str(old.get("lastError") or ""),
                "updatedAt": iso_now(),
            }
            self.store.save(doc)
        return self.get_wechat(user_token)

    def _wechat_send_one(self, provider: str, cfg: dict[str, Any], title: str,
                         body: str) -> tuple[bool, str]:
        """按各公众号官方接口发送；失败只记录原因，不阻断 Bark 主通道。"""
        try:
            timeout = 8
            if provider == "serverChan":
                key = str(cfg.get("sendKey") or "").strip()
                if not key:
                    return False, "未填 SendKey"
                url = f"https://sctapi.ftqq.com/{key}.send"
                data = urllib.parse.urlencode({"title": title[:100], "desp": body[:2000]}).encode()
                req = urllib.request.Request(url, data=data, method="POST")
            elif provider == "pushPlus":
                token = str(cfg.get("token") or "").strip()
                if not token:
                    return False, "未填 PushPlus token"
                url = "https://www.pushplus.plus/send"
                payload = {"token": token, "title": title[:100],
                           "content": body[:2000], "template": "txt"}
                req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json"},
                                             method="POST")
            elif provider == "wxPusher":
                app_token = str(cfg.get("appToken") or "").strip()
                if not app_token:
                    return False, "未填 WxPusher appToken"
                uids = [x.strip() for x in str(cfg.get("uids") or "").replace("，", ",").split(",")
                        if x.strip()]
                url = "https://wxpusher.zjiecode.com/api/send/message"
                payload = {"appToken": app_token, "content": body[:2000],
                           "summary": title[:100], "contentType": 1, "uids": uids}
                if not uids:
                    payload.pop("uids")
                    payload["topicIds"] = [int(x) for x in re.findall(r"\d+", str(cfg.get("topicIds") or ""))]
                req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json"},
                                             method="POST")
            elif provider == "miao":
                mid = str(cfg.get("id") or "").strip()
                if not mid:
                    return False, "未填喵提醒提醒码"
                url = "https://miaotixing.com/trigger"
                data = urllib.parse.urlencode({"id": mid, "text": f"{title}\n{body}"[:2000],
                                               "type": "json"}).encode()
                req = urllib.request.Request(url, data=data, method="POST")
            else:
                return False, "未知渠道"
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(400).decode("utf-8", "ignore")
                code = int(getattr(resp, "status", 200) or 200)
                if code >= 300:
                    return False, f"HTTP {code}"
                if provider in ("serverChan", "pushPlus", "wxPusher"):
                    try:
                        obj = json.loads(raw)
                        if obj.get("code") not in (0, 200, None) and obj.get("success") is not True:
                            return False, str(obj.get("message") or obj.get("msg") or raw)[:160]
                    except Exception:
                        pass
                return True, ""
        except Exception as exc:
            return False, str(exc)[:160]

    def wechat_deliver(self, user_token: str, title: str, body: str) -> dict[str, Any]:
        cfg = self.get_wechat(user_token)
        if not cfg.get("ok") or not cfg.get("enabled"):
            return {"ok": False, "skipped": True}
        sent, errors = 0, []
        jobs = []
        for key in self.WECHAT_PROVIDERS:
            p = (cfg.get("providers") or {}).get(key) or {}
            if p.get("enabled"):
                jobs.append((key, p))
        # 四个渠道并行，最坏 8 秒，不再串行 4×8=32 秒阻塞 dispatch/broadcast 线程。
        if jobs:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as pool:
                futures = {pool.submit(self._wechat_send_one, key, p, title, body): key
                           for key, p in jobs}
                for fut in concurrent.futures.as_completed(futures):
                    key = futures[fut]
                    try:
                        ok, err = fut.result()
                    except Exception as exc:
                        ok, err = False, str(exc)[:160]
                    if ok:
                        sent += 1
                    elif err:
                        errors.append(f"{key}:{err}")
        with self.store.lock:
            d = self.store.doc()
            u = d["users"].get(str(user_token or ""))
            if isinstance(u, dict) and isinstance(u.get("wechat"), dict):
                u["wechat"]["lastAt"] = iso_now()
                u["wechat"]["lastSent"] = sent
                u["wechat"]["lastError"] = "; ".join(errors)[:300]
                if sent > 0:
                    u["wechat"]["lastOkAt"] = iso_now()
                self.store.save(d)
        return {"ok": sent > 0, "sent": sent, "errors": errors}

    def test_wechat(self, user_token: str) -> dict[str, Any]:
        cfg = self.get_wechat(user_token)
        if not cfg.get("ok"):
            return cfg
        if not cfg.get("enabled"):
            return {"ok": False, "error": "wechat_disabled",
                    "message": "微信总开关未打开，先打开再测试"}
        results = {}
        for key in self.WECHAT_PROVIDERS:
            p = (cfg.get("providers") or {}).get(key) or {}
            if not p.get("enabled"):
                continue
            ok, err = self._wechat_send_one(key, p, "公寓管家 · 微信推送测试",
                                            f"这是一条测试通知。\n时间：{time_string()}")
            results[key] = {"ok": ok, "error": err}
        ok_any = any(v.get("ok") for v in results.values())
        errors = [str(v.get("error") or "") for v in results.values() if not v.get("ok")]
        if not results:
            errors = ["没有启用任何公众号渠道"]
        with self.store.lock:
            doc = self.store.doc()
            user = doc["users"].get(str(user_token or ""))
            if isinstance(user, dict):
                cfg_raw = user.get("wechat") if isinstance(user.get("wechat"), dict) else {}
                cfg_raw["lastOkAt"] = iso_now() if ok_any else str(cfg_raw.get("lastOkAt") or "")
                cfg_raw["lastError"] = "" if ok_any else ("；".join(errors)[:300] or "测试失败")
                cfg_raw["updatedAt"] = iso_now()
                user["wechat"] = cfg_raw
                self.store.save(doc)
        return {"ok": ok_any, "results": results,
                "error": "" if ok_any else ("；".join(errors)[:300] or "测试失败")}

    # ---- 企业微信通道：用户级接入（App 只填 UserID）----
    def get_wecom(self, user_token: str) -> dict[str, Any]:
        user = self.store.get_user(user_token)
        if not isinstance(user, dict):
            return {"ok": False, "error": "unknown_user"}
        cfg = self._wecom_user_cfg(user)
        g = self._wecom_global()
        return {
            "ok": True,
            **cfg,
            "pushEnabled": self._push_allowed(user),
            "globalEnabled": bool(g.get("enabled")),
            "followQrAvailable": bool(str(g.get("followQrData") or "").strip()
                                      or str(g.get("followQrUrl") or "").strip()),
            "followQrUpdatedAt": str(g.get("followQrUpdatedAt") or ""),
        }

    def set_wecom(self, user_token: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {"ok": False, "error": "bad_request"}
        with self.store.lock:
            doc = self.store.doc()
            user = doc["users"].get(str(user_token or ""))
            if not isinstance(user, dict):
                return {"ok": False, "error": "unknown_user"}
            old = user.get("wecom") if isinstance(user.get("wecom"), dict) else {}
            old_cfg = self._wecom_user_cfg(user)
            enabled = old_cfg["enabled"]
            if "enabled" in payload:
                enabled = bool(payload.get("enabled"))
            user_id = old_cfg["userId"]
            if "userId" in payload or "userid" in payload:
                user_id = str(payload.get("userId", payload.get("userid", "")) or "").strip()[:128]
                if user_id and (re.search(r"\s", user_id) or "|" in user_id):
                    return {"ok": False, "error": "bad_wecom_user_id",
                            "message": "UserID 不能包含空格或竖线"}
            if enabled and not user_id:
                return {"ok": False, "error": "wecom_user_id_required",
                        "message": "先填写企业微信 UserID 再打开"}
            copy_modules = dict(old_cfg["modules"])
            incoming = payload.get("modules")
            if isinstance(incoming, dict):
                for module in WECOM_MODULES:
                    if module in incoming and module != "system":
                        copy_modules[module] = bool(incoming.get(module))
            # 旧档案里可能有 system=False；升级后统一强制开启，避免老账号收不到系统通知。
            copy_modules["system"] = True
            changed_id = user_id != old_cfg["userId"]
            user["wecom"] = {
                "enabled": enabled,
                "userId": user_id,
                "modules": copy_modules,
                "verifiedAt": "" if changed_id else old_cfg["verifiedAt"],
                "lastOkAt": "" if changed_id else old_cfg["lastOkAt"],
                "lastError": "" if changed_id else old_cfg["lastError"],
                "updatedAt": iso_now(),
            }
            # 只开企微时，关掉企微板块也要像 Bark/微信一样清掉待办/经营提醒，
            # 否则 run_due_reminders 会因为没有可用通道而永远跳过这些待发项。
            g = self._wecom_global(doc)
            prefs = user.get("prefs") if isinstance(user.get("prefs"), dict) else {}
            push_allowed = prefs.get("pushEnabled", True) is not False
            bark_map = prefs.get("modules") if isinstance(prefs.get("modules"), dict) else {}
            wx_map = prefs.get("wechatModules") if isinstance(prefs.get("wechatModules"), dict) else {}
            all_rem = user.get("reminders") if isinstance(user.get("reminders"), dict) else {}
            for off in ("todo", "business"):
                wx_active = push_allowed and (wx_map.get(off, True) is not False) and self._wechat_ready(user)
                wecom_active = (push_allowed and bool(g.get("enabled")) and enabled and bool(user_id)
                                and copy_modules.get(off, True) is not False)
                if ((not push_allowed or bark_map.get(off, True) is False) and not wx_active
                        and not wecom_active):
                    for src in [k for k, v in all_rem.items()
                                if isinstance(v, list) and v
                                and isinstance(v[0], dict)
                                and str(v[0].get("module") or "todo") == off]:
                        all_rem.pop(src, None)
            user["reminders"] = all_rem
            user["updated_at"] = iso_now()
            doc["users"][str(user_token)] = user
            self.store.save(doc)
        return self.get_wecom(user_token)

    def clear_wecom_user(self, user_token: str) -> dict[str, Any]:
        """后台移除某用户的企业微信接入（关闭用户开关并清空 UserID）。"""
        return self.set_wecom(str(user_token or ""), {"enabled": False, "userId": ""})

    def test_wecom(self, user_token: str) -> dict[str, Any]:
        user = self.store.get_user(user_token)
        if not isinstance(user, dict):
            return {"ok": False, "error": "unknown_user"}
        if not self._push_allowed(user):
            return {"ok": False, "configured": False, "error": "push_disabled",
                    "message": "该用户推送权限已关闭"}
        g = self._wecom_global()
        cfg = self._wecom_user_cfg(user)
        if not g.get("enabled"):
            return {"ok": False, "configured": False, "error": "global_disabled",
                    "message": "后台还没有开启企业微信通道"}
        if not cfg["enabled"]:
            return {"ok": False, "configured": False, "error": "wecom_disabled",
                    "message": "企业微信开关未打开"}
        if not cfg["userId"]:
            return {"ok": False, "configured": False, "error": "wecom_user_id_required",
                    "message": "还没有填写企业微信 UserID"}
        return self.wecom_deliver(
            user_token, "system", "test", "公寓管家 · 企业微信推送测试",
            f"通道已接入。\nUserID：{cfg['userId']}\n时间：{iso_now()}",
            data={"wecomTest": True})

    def wecom_qr(self) -> dict[str, Any]:
        g = self._wecom_global()
        data = str(g.get("followQrData") or "").strip()
        url = str(g.get("followQrUrl") or "").strip()
        if not data and not url:
            return {"ok": False, "error": "qr_not_uploaded",
                    "message": "后台还没有上传微信关注码"}
        return {"ok": True, "data": data, "url": url,
                "updatedAt": str(g.get("followQrUpdatedAt") or "")}

    def _wecom_relay(self, method: str, path: str,
                     payload: dict[str, Any] | None = None) -> dict[str, Any]:
        g = self._wecom_global()
        base = str(g.get("relayUrl") or DEFAULT_WECOM_RELAY).rstrip("/")
        token = wecom_setup_token()
        if not token:
            return {"ok": False, "error": "setup_token_missing",
                    "message": "服务器没有配置 WECOM_SETUP_TOKEN，无法管理企微中继"}
        data = None
        headers = {"X-Setup-Token": token, "Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                raw = resp.read(1024 * 1024)
                obj = json.loads(raw.decode("utf-8", "replace"))
                return obj if isinstance(obj, dict) else {"ok": False, "error": "bad_relay_response"}
        except urllib.error.HTTPError as exc:
            raw = exc.read(4096).decode("utf-8", "replace")
            try:
                obj = json.loads(raw)
                return obj if isinstance(obj, dict) else {"ok": False, "error": raw[:300]}
            except Exception:
                return {"ok": False, "error": f"HTTP {exc.code}: {raw[:300]}"}
        except Exception as exc:
            return {"ok": False, "error": "relay_unreachable", "message": str(exc)[:300]}

    def wecom_relay_status(self) -> dict[str, Any]:
        return self._wecom_relay("GET", "/api/status")

    def wecom_relay_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._wecom_relay("POST", "/api/config", payload)

    def wecom_relay_test(self, touser: str = "", title: str = "公寓管家 · 企业微信测试",
                         body: str = "") -> dict[str, Any]:
        payload: dict[str, Any] = {"title": title[:120],
                                   "body": (body or f"这是后台企业微信通道测试。\n时间：{iso_now()}")[:1800]}
        if str(touser or "").strip():
            payload["touser"] = str(touser).strip()[:128]
        return self._wecom_relay("POST", "/api/test", payload)

    def wecom_deliver(self, user_token: str, module: str, event_type: str,
                      title: str, body: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """按用户 UserID 发企微；不依赖 Bark 是否存在，也不把微信副本逻辑套进来。"""
        doc = self.store.doc()
        user = doc["users"].get(str(user_token or ""))
        if not isinstance(user, dict):
            return {"ok": False, "configured": False, "error": "unknown_user"}
        g = self._admin_push(doc).get("wecom") or {}
        cfg = self._wecom_user_cfg(user)
        if not g.get("enabled"):
            return {"ok": False, "configured": False, "skipped": True, "error": "global_disabled"}
        if not cfg["enabled"]:
            return {"ok": False, "configured": False, "skipped": True, "error": "wecom_disabled"}
        if not cfg["userId"]:
            return {"ok": False, "configured": False, "skipped": True,
                    "error": "wecom_user_id_required"}
        if cfg["modules"].get(str(module), True) is False:
            return {"ok": False, "configured": True, "skipped": True, "error": "module_disabled"}
        wc_title, wc_body, _, _, _ = self._customize(
            "wecom", module, event_type, title, body, "", data)
        wc_title = wc_title[:120]
        wc_body = truncate_utf8(wc_body, 1900)
        relay = self._wecom_relay("POST", "/push", {
            "touser": cfg["userId"],
            "title": wc_title,
            "body": wc_body,
            "module": module,
            "event": event_type,
        })
        ok = relay.get("ok") is True
        with self.store.lock:
            d = self.store.doc()
            u = d["users"].get(str(user_token or ""))
            if isinstance(u, dict) and isinstance(u.get("wecom"), dict):
                if ok:
                    u["wecom"]["lastOkAt"] = iso_now()
                    u["wecom"]["lastError"] = ""
                    if not u["wecom"].get("verifiedAt"):
                        u["wecom"]["verifiedAt"] = iso_now()
                else:
                    u["wecom"]["lastError"] = str(
                        relay.get("error") or relay.get("message") or "发送失败")[:300]
                u["wecom"]["updatedAt"] = iso_now()
                self.store.save(d)
        return {
            "ok": ok,
            "configured": True,
            "userId": cfg["userId"],
            "title": wc_title,
            "error": "" if ok else str(relay.get("error") or relay.get("message") or "发送失败")[:300],
            "msgid": str(relay.get("msgid") or ""),
        }

    def send_test(self, user_token: str,
                  channels: list[str] | None = None) -> dict[str, Any]:
        user = self.store.get_user(user_token)
        if not user:
            return {"ok": False, "reason": "unknown_user", "sent": 0, "total": 0}
        return self.dispatch(
            user_token, "system", "test", "公寓管家推送通道测试",
            f"通道正常 · {iso_now()} · 本条仅发送到你账号绑定的设备。",
            level="active", channels=channels)

    def test_template(self, user_token: str, module: str, event_type: str,
                      channel: str) -> dict[str, Any]:
        """按当前选中的通道 + 模块/事件模板发一条测试；调用方保证只发管理员。"""
        channel = str(channel or "bark").strip().lower()
        if channel not in CHANNEL_ORDER:
            return {"ok": False, "reason": "bad_channel", "sent": 0, "total": 0}
        module = str(module or "system")[:32]
        event_type = str(event_type or "test")[:32]
        if module == "meter":
            title = "【测试】电表通知模板"
            body = "1座1043A 剩余 12.5 度（阈值 30 度），请及时充值。"
            data = {"label": "1座1043A", "room": "1座1043A", "uid": "011064",
                    "remain": "12.5", "threshold": "30", "test": True}
        elif module == "house":
            # 测试消息必须跟随所选动作，否则后台改完“编辑保存/修改房号/删除房源”
            # 再点测试，看到的仍是“新增房源”，无法判断模板是否生效。
            action = (event_type if event_type in
                      ("新增房源", "编辑保存", "修改房号", "删除房源") else "新增房源")
            now_text = time.strftime("%Y-%m-%d %H:%M")
            short_time = time.strftime("%m-%d %H:%M")
            fields = {"roomNo": "2334上", "tower": 1, "landlord": "康",
                      "layout": "单间", "price": 1100, "password": "1234",
                      "remark": "近地铁", "status": "available"}
            room_key, old_key, new_key = "1-2334上", "", ""
            if action == "新增房源":
                title = "【测试】房源新增 · 1-2334上"
                body = (f"涛(iPhone) 新增房源（{short_time}）："
                        "租金 1100，房东 康，状态 待租")
                change_summary = "新增房源"
                media_changed = {"added": 2, "removed": 0}
            elif action == "编辑保存":
                title = "【测试】房源编辑 · 1-2334上"
                body = (f"涛(iPhone) 编辑保存（{short_time}）："
                        "租金 1000→1100，备注 近地铁")
                change_summary = "租金 1000→1100；备注 近地铁"
                media_changed = {"added": 1, "removed": 0}
            elif action == "修改房号":
                old_key, new_key, room_key = "1-2334", "1-2334上", "1-2334上"
                title = "【测试】房源改号 · 1-2334→1-2334上"
                body = (f"涛(iPhone) 修改房号（{short_time}）："
                        "房号 1-2334→1-2334上")
                change_summary = "房号 1-2334→1-2334上"
                media_changed = {"added": 0, "removed": 0}
            else:
                title = "【测试】房源删除 · 1-2334上"
                body = f"涛(iPhone) 删除房源（{short_time}）：1-2334上 已删除"
                change_summary = "彻底删除房源"
                media_changed = {"added": 0, "removed": 0}
            data = {"title": title, "body": body, "test": True,
                    "roomKey": room_key, "fields": fields,
                    "operator": "涛(iPhone)", "eventTime": now_text,
                    "action": action, "changeSummary": change_summary,
                    "mediaChanged": media_changed,
                    "oldRoomKey": old_key, "newRoomKey": new_key}
        elif module == "todo":
            title = "【测试】待办提醒模板"
            body = "有一条待办将在 10 分钟后到期，请及时处理。"
            data = {"title": "待办提醒", "body": body, "test": True}
        elif module == "business":
            title = "【测试】经营提醒模板"
            body = "1座2334上 租期将在 3 天后到期，请提前联系租客。"
            data = {"title": "经营提醒", "body": body, "test": True}
        else:
            title = "【测试】系统通知模板"
            body = "这是一条系统通知模板测试。"
            data = {"title": "系统通知", "body": body, "test": True}
        result = self.dispatch(user_token, module, event_type, title, body,
                               data=data, channels=[channel], dedup=False)
        if isinstance(result, dict):
            matched = self._matched_template_key(channel, module, event_type)
            result["templateKey"] = matched or f"{module}:{event_type}"
            result["templateApplied"] = bool(matched)
        return result


    # ---- 通知文案模板（用户级，存 notify.json）----

    def get_templates(self, user_token: str, module: str = "meter") -> dict[str, dict] | None:
        defaults = DEFAULT_TEMPLATES.get(module)
        if defaults is None:
            return None
        with self.store.lock:
            user = self.store.doc()["users"].get(user_token)
            if not isinstance(user, dict):
                return None
            saved_m = (user.get("templates") or {}).get(module, {})
            saved_m = saved_m if isinstance(saved_m, dict) else {}
            return {key: normalize_template(saved_m.get(key), dflt)
                    for key, dflt in defaults.items()}

    def set_templates(self, user_token: str, module: str, raw: Any) -> dict[str, dict] | None:
        defaults = DEFAULT_TEMPLATES.get(module)
        if defaults is None:
            return None
        raw = raw if isinstance(raw, dict) else {}
        with self.store.lock:
            doc = self.store.doc()
            user = doc["users"].get(user_token)
            if not isinstance(user, dict):
                return None
            saved_m = user.setdefault("templates", {}).setdefault(module, {})
            for key, dflt in defaults.items():
                if key in raw and isinstance(raw[key], dict):
                    saved_m[key] = normalize_template(raw[key], dflt)
            user["updated_at"] = iso_now()
            doc["users"][user_token] = user
            self.store.save(doc)
            return {key: normalize_template(saved_m.get(key), dflt)
                    for key, dflt in defaults.items()}

    def render_meter(self, user_token: str, event_key: str,
                     variables: dict[str, Any]) -> tuple[str, str, str] | None:
        """返回渲染后的 (title, subtitle, body)；用户不存在返回 None，调用方走硬编码兜底。"""
        tpls = self.get_templates(user_token, "meter")
        if not tpls or event_key not in tpls:
            return None
        tpl = tpls[event_key]
        vars_copy = dict(variables)
        vars_copy["time"] = time_string() if tpl["showTime"] else ""
        return (render_text(tpl["title"], vars_copy),
                render_text(tpl["subtitle"], vars_copy),
                render_text(tpl["body"], vars_copy))

    def preview_template(self, user_token: str, module: str, event_key: str) -> dict[str, Any]:
        if event_key not in DEFAULT_TEMPLATES.get(module, {}):
            return {"ok": False, "error": "unknown_event"}
        sample = {"label": "示例房号", "uid": "012334", "remain": "12.5", "threshold": "30"}
        rendered = self.render_meter(user_token, event_key, sample)
        if rendered is None:
            return {"ok": False, "error": "unauthorized"}
        title, subtitle, body = rendered
        return self.dispatch(user_token, module, "preview_" + event_key, title, body,
                             subtitle=subtitle, data={"preview": True})


# ---------------------------------------------------------------------------
# HTTP 挂载（复用 meter_api 的 handler：_send / _read_json / headers / client_address）
# ---------------------------------------------------------------------------

_fail_lock = threading.Lock()
_fails: dict[str, list[float]] = {}


def _rate_limited(ip: str) -> bool:
    now = time.time()
    with _fail_lock:
        arr = [t for t in _fails.get(ip, []) if now - t < ENROLL_WINDOW_SEC]
        _fails[ip] = arr
        return len(arr) >= ENROLL_MAX_FAILS


def _add_fail(ip: str) -> None:
    with _fail_lock:
        _fails.setdefault(ip, []).append(time.time())


def _clear_fails(ip: str) -> None:
    with _fail_lock:
        _fails.pop(ip, None)


def _bearer(handler: Any) -> str:
    h = ""
    try:
        h = handler.headers.get("Authorization") or ""
    except Exception:
        h = ""
    return h[7:].strip() if h.startswith("Bearer ") else ""


def route_request(handler: Any, method: str, path: str, hub: HubRuntime) -> bool:
    """处理 /api/notify/*；不属于本模块返回 False 交回主路由。任何本前缀路径都算已处理。"""
    if not path.startswith(PREFIX):
        return False
    sub = path[len(PREFIX):].strip("/")
    method = method.upper()

    def send(code: int, obj: dict[str, Any]) -> bool:
        try:
            handler._send(obj, code)
        except Exception:
            log.exception("notify 响应写出失败")
        return True

    try:
        ip = handler.client_address[0] if getattr(handler, "client_address", None) else "?"
        token = _bearer(handler)
        auth_user = hub.store.get_user(token) if token else None

        # 健康探针（无鉴权）
        if sub == "health" and method == "GET":
            users, devices = hub.store.counts()
            return send(200, {"ok": True, "service": "notify-hub", "users": users,
                              "devices": devices, "time": iso_now()})

        # 注册 / 首次绑定 / 已登录更新（Bearer 可选：有有效 token 走更新，否则凭 code 新建）
        if sub == "register" and method == "POST":
            body = handler._read_json()
            if body is None:
                return send(400, {"ok": False, "error": "bad_json"})
            # b55：Bearer 可能是通知中心 nt_ 令牌，也可能是 App 已绑定服务器的租户持久令牌。
            tenant_token = ""
            if auth_user is None and token and hub.tenant_token_checker:
                try:
                    if hub.tenant_token_checker(token):
                        tenant_token = token
                except Exception:
                    log.exception("租户令牌校验失败")
            if auth_user is None and not tenant_token and _rate_limited(ip):
                return send(429, {"ok": False, "error": "too_many_attempts"})
            token_arg = token if auth_user is not None else str(body.get("token") or "")
            view, err = hub.register(
                code=str(body.get("code") or ""),
                token=token_arg,
                username=str(body.get("username") or body.get("name") or ""),
                bark_key=str(body.get("barkKey") or body.get("bark_key") or body.get("key") or ""),
                device_name=str(body.get("deviceName") or body.get("device_name") or ""),
                platform=str(body.get("platform") or ""),
                server_base=str(body.get("serverBase") or body.get("server_base") or ""),
                source_device_id=str(body.get("sourceDeviceId") or body.get("source_device_id") or ""),
                tenant_token=tenant_token,
            )
            if err:
                if auth_user is None and not tenant_token and err == "invalid_code":
                    _add_fail(ip)
                status = {"invalid_code": 403, "username_exists": 409,
                          "invalid_bark_key": 400, "device_limit": 400}.get(err, 400)
                return send(status, {"ok": False, "error": err})
            _clear_fails(ip)
            return send(200, view or {"ok": True})

        # 以下端点必须登录
        if auth_user is None:
            # b44：未授权的 POST 也要先消费请求体，否则 keep-alive 下残留 JSON
            # 会污染下一条 GET 的请求行，出现 "{}GET ..." 的假 501。
            if method == "POST" and int(handler.headers.get("Content-Length") or 0) > 0:
                handler._read_json()
            return send(401, {"ok": False, "error": "unauthorized"})

        if sub == "channels" and method == "GET":
            return send(200, hub.channels_status(token))

        if sub == "me" and method == "GET":
            return send(200, hub.public_view(auth_user))

        if sub == "events" and method == "GET":
            view = hub.public_view(auth_user, include_events=True)
            return send(200, {"ok": True, "events": view.get("events", [])})

        if sub == "test" and method == "POST":
            # b44：这个 POST 请求带 {} 请求体；旧路由没读 body，长连接下残留的 "{}"
            # 会拼到下一条请求行开头，服务器把它当成 "{}GET" 方法直接回 501。
            # 先消费请求体，再执行测试，彻底消除“通知收到但弹 HTTP 501”。
            body = handler._read_json()
            if body is None:
                return send(400, {"ok": False, "error": "bad_json"})
            return send(200, hub.send_test(token))

        if sub == "wechat" and method == "GET":
            return send(200, hub.get_wechat(token))
        if sub == "wechat" and method == "POST":
            body = handler._read_json()
            if body is None:
                return send(400, {"ok": False, "error": "bad_json"})
            return send(200, hub.set_wechat(token, body))
        if sub == "wechat/test" and method == "POST":
            body = handler._read_json()
            if body is None:
                return send(400, {"ok": False, "error": "bad_json"})
            return send(200, hub.test_wechat(token))

        if sub == "wecom" and method == "GET":
            return send(200, hub.get_wecom(token))
        if sub == "wecom" and method == "POST":
            body = handler._read_json()
            if body is None:
                return send(400, {"ok": False, "error": "bad_json"})
            return send(200, hub.set_wecom(token, body))
        if sub == "wecom/test" and method == "POST":
            body = handler._read_json()
            if body is None:
                return send(400, {"ok": False, "error": "bad_json"})
            return send(200, hub.test_wecom(token))
        if sub == "wecom/qr" and method == "GET":
            return send(200, hub.wecom_qr())
        if sub == "wecom/relay" and method == "GET":
            return send(200, hub.wecom_relay_status())

        if sub == "prefs" and method == "POST":
            body = handler._read_json()
            if body is None:
                return send(400, {"ok": False, "error": "bad_json"})
            enabled = body["enabled"] if "enabled" in body else _UNSET
            push_enabled = body["pushEnabled"] if "pushEnabled" in body else _UNSET
            modules = body.get("modules") if isinstance(body.get("modules"), dict) else None
            wechat_modules = body.get("wechatModules") if isinstance(body.get("wechatModules"), dict) else None
            username = body["username"] if "username" in body else _UNSET
            view, err = hub.set_prefs(token, enabled=enabled, modules=modules,
                                      username=username, wechat_modules=wechat_modules,
                                      push_enabled=push_enabled)
            if err:
                return send(400, {"ok": False, "error": err})
            return send(200, view or {"ok": True})

        if sub == "devices" and method == "POST":
            body = handler._read_json()
            if body is None:
                return send(400, {"ok": False, "error": "bad_json"})
            action = str(body.get("action") or "remove")
            if action == "remove":
                view = hub.remove_device(
                    token,
                    device_id=str(body.get("deviceId") or body.get("device_id") or ""),
                    bark_key=str(body.get("barkKey") or body.get("bark_key") or ""),
                )
                if view is None:
                    return send(401, {"ok": False, "error": "unauthorized"})
                return send(200, view)
            if action == "rename":
                # b44：设备自定义名称。set_device_prefs 已支持 name，但旧路由只开放 remove。
                view, err = hub.set_device_prefs(
                    token,
                    str(body.get("deviceId") or body.get("device_id") or ""),
                    name=str(body.get("name") or "")[:60])
                if err:
                    code = 401 if err == "unauthorized" else (404 if err == "device_not_found" else 400)
                    return send(code, {"ok": False, "error": err})
                return send(200, view or {"ok": True})
            return send(400, {"ok": False, "error": "unsupported_action"})

        if sub == "reminders" and method == "POST":
            body = handler._read_json()
            if body is None:
                return send(400, {"ok": False, "error": "bad_json"})
            view, err = hub.replace_reminders(
                token,
                str(body.get("source") or ""),
                body.get("reminders") if isinstance(body.get("reminders"), list) else None,
                module=str(body.get("module") or "todo"),
            )
            if err:
                status = 401 if err == "unauthorized" else 400
                return send(status, {"ok": False, "error": err})
            return send(200, view or {"ok": True})

        # 通知文案模板：读取 / 保存 / 预览（预览会按当前模板真实推送到该用户设备）
        if sub == "templates/meter" and method == "GET":
            tpls = hub.get_templates(token, "meter")
            if tpls is None:
                return send(404, {"ok": False, "error": "module_not_found"})
            return send(200, {"ok": True, "module": "meter", "templates": tpls})

        if sub == "templates/meter" and method == "POST":
            body = handler._read_json()
            if body is None:
                return send(400, {"ok": False, "error": "bad_json"})
            raw_tpls = body.get("templates") if isinstance(body.get("templates"), dict) else body
            tpls = hub.set_templates(token, "meter", raw_tpls)
            if tpls is None:
                return send(404, {"ok": False, "error": "module_not_found"})
            return send(200, {"ok": True, "module": "meter", "templates": tpls})

        if sub == "templates/meter/preview" and method == "POST":
            body = handler._read_json()
            event_key = str((body or {}).get("eventKey") or "low")
            return send(200, hub.preview_template(token, "meter", event_key))

        if sub.startswith("register") or sub in ("me", "events", "channels", "test", "prefs", "devices", "reminders", "health", "wecom", "wecom/test", "wecom/qr", "wecom/relay"):
            return send(405, {"ok": False, "error": "method_not_allowed"})
        return send(404, {"ok": False, "error": "not_found"})

    except Exception:
        log.exception("notify 路由处理异常 path=%s method=%s", path, method)
        return send(500, {"ok": False, "error": "notify_server_error"})
