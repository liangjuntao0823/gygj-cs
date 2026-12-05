#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公寓管家 · 管理后台 —— 服务器看板与进程控制（admin_sys）
=========================================================
- 纯标准库读取 /proc、/proc/meminfo、/proc/stat、/proc/net/dev、shutil.disk_usage；
  CPU/网络速率用短采样计算，不依赖 psutil。
- 进程控制只开放白名单内、为 App 服务的 unit；命令参数取自白名单 dict，
  绝不接受前端传入任意服务名或 shell 串。
- 边界（用户既定口径）：
    * meter-watch（8082，本服务）：允许 start / restart / stop。
    * bark-server（8081，v2.4.0）：只读展示状态，不提供启停/重启。
    * wecom-push（8090，企业微信中继）：允许 start / restart / stop。
    * jianli-majiang（8878）：只展示运行状态并允许 start / restart / stop。

流量 KPI 口径：按服务器出网流量（tx）累计，套餐默认 300GB/月；累计状态落盘
admin_traffic.json，服务重启不丢，跨月自动归零。
- 所有控制动作与后台写操作写入审计记录，落盘到 admin_audit.json，
  跨服务重启保留，供后台「操作日志」查看。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

# 白名单：key=systemd unit；can_control=False 的只展示不操作
SERVICES: dict[str, dict[str, Any]] = {
    "meter-watch.service": {
        "display": "meter-watch（值守 + 同步 API · 8082）",
        "can_control": True,
        "desc": "电表云端值守、房源同步 API、通知中心、管理后台入口",
    },
    "bark-server.service": {
        "display": "bark-server（自建推送 · 8081）",
        "can_control": False,
        "desc": "APNs 投递层，v2.4.0 锁定版本，仅展示状态",
    },
    "wecom-push.service": {
        "display": "wecom-push（企业微信中继 · 8090）",
        "can_control": True,
        "desc": "企业微信应用消息中继；后台「推送通道」里的企微配置和测试都经过它",
    },
    "jianli-majiang.service": {
        "display": "jianli-majiang（麻将服务 · 8878）",
        "can_control": True,
        "desc": "监利红中麻将服务，systemd 常驻；与公寓管家数据相互独立",
    },
}

SYSTEMCTL_TIMEOUT = 10.0
NET_SAMPLE_SEC = 0.25
AUDIT_CAP = 500
AUDIT_FILE = "admin_audit.json"
TRAFFIC_FILE = "admin_traffic.json"
MONTHLY_TRAFFIC_QUOTA_BYTES = 300_000_000_000  # 300GB/月（出网流量）
BOOT_SEED_WINDOW_SEC = 24 * 3600


def _read_lines(path: str) -> list[str]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.readlines()
    except OSError:
        return []


def _cpu_totals() -> tuple[int, int]:
    """返回 (空闲 jiffies, 总 jiffies)，取自 /proc/stat 首行 cpu。"""
    lines = _read_lines("/proc/stat")
    if not lines:
        return 0, 1
    parts = lines[0].split()
    if len(parts) < 5 or parts[0] != "cpu":
        return 0, 1
    vals = [int(x) for x in parts[1:] if x.isdigit()]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return idle, sum(vals)


def _mem() -> dict[str, int]:
    info: dict[str, int] = {}
    for line in _read_lines("/proc/meminfo"):
        parts = line.split(":")
        if len(parts) == 2:
            try:
                info[parts[0].strip()] = int(parts[1].strip().split()[0]) * 1024
            except (ValueError, IndexError):
                pass
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    used = max(0, total - avail)
    return {"total": total, "used": used, "free": info.get("MemFree", 0),
            "available": avail}


def _net_counters() -> tuple[int, int]:
    """所有非回环网卡的累计收发字节；回环不算服务器对外流量。"""
    rx = tx = 0
    for line in _read_lines("/proc/net/dev")[2:]:
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        if iface.strip() == "lo":
            continue
        vals = rest.split()
        if len(vals) >= 10:
            try:
                rx += int(vals[0])
                tx += int(vals[8])
            except ValueError:
                pass
    return rx, tx


def _loadavg() -> list[float]:
    try:
        return [float(x) for x in os.getloadavg()]
    except OSError:
        return [0.0, 0.0, 0.0]


def _cpu_percent() -> float:
    idle1, total1 = _cpu_totals()
    time.sleep(NET_SAMPLE_SEC)
    idle2, total2 = _cpu_totals()
    idle_d, total_d = idle2 - idle1, total2 - total1
    if total_d <= 0:
        return 0.0
    return round(max(0.0, min(100.0, (1 - idle_d / total_d) * 100)), 1)


class SystemBoard:
    def __init__(self, audit_path: str | os.PathLike[str] | None = None,
                 traffic_path: str | os.PathLike[str] | None = None,
                 monthly_quota_bytes: int = MONTHLY_TRAFFIC_QUOTA_BYTES) -> None:
        self._audit_lock = threading.Lock()
        self._audit_path = Path(audit_path) if audit_path else None
        self._audit: list[dict[str, Any]] = self._load_audit()
        self._traffic_lock = threading.Lock()
        self._traffic_path = Path(traffic_path) if traffic_path else None
        self._traffic: dict[str, Any] = self._load_traffic()
        self._monthly_quota_bytes = max(0, int(monthly_quota_bytes))

    # ---- 月流量累计（出网计费口径）----
    def _load_traffic(self) -> dict[str, Any]:
        path = self._traffic_path
        if path is None:
            return {}
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {}
        if not isinstance(doc, dict):
            return {}
        return {
            "month": str(doc.get("month") or ""),
            "usedIn": max(0, int(doc.get("usedIn") or 0)),
            "usedOut": max(0, int(doc.get("usedOut") or 0)),
            "lastRx": max(0, int(doc.get("lastRx") or 0)),
            "lastTx": max(0, int(doc.get("lastTx") or 0)),
            "updatedAt": str(doc.get("updatedAt") or ""),
        }

    def _save_traffic_locked(self) -> None:
        path = self._traffic_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps({"version": 1, **self._traffic},
                                      ensure_ascii=False, indent=2),
                           encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
        except OSError:
            pass

    @staticmethod
    def _boot_epoch() -> float:
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as f:
                up = float(f.read().split()[0])
            return time.time() - up
        except (OSError, ValueError, IndexError):
            return time.time()

    def update_traffic(self, rx: int, tx: int, month: str | None = None,
                       seed_current: bool | None = None) -> dict[str, Any]:
        """累计本月出网流量。首次初始化时，若开机时间离月初不超过 24 小时，
        用当前计数器近似当月已用量；否则从本次采样开始计。"""
        now_month = month or time.strftime("%Y-%m")
        rx = max(0, int(rx))
        tx = max(0, int(tx))
        if seed_current is None:
            boot = self._boot_epoch()
            month_start = time.mktime(time.strptime(now_month + "-01 00:00:00",
                                                    "%Y-%m-%d %H:%M:%S"))
            seed_current = boot >= month_start - BOOT_SEED_WINDOW_SEC
        with self._traffic_lock:
            state = dict(self._traffic or {})
            if not state or state.get("month") != now_month:
                state = {
                    "month": now_month,
                    "usedIn": rx if seed_current else 0,
                    "usedOut": tx if seed_current else 0,
                    "lastRx": rx,
                    "lastTx": tx,
                    "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            else:
                last_rx = int(state.get("lastRx") or 0)
                last_tx = int(state.get("lastTx") or 0)
                # 计数器变小说明重启过：从 0 起算，当前计数器就是本次开机后的流量。
                d_rx = rx - last_rx if rx >= last_rx else rx
                d_tx = tx - last_tx if tx >= last_tx else tx
                state["usedIn"] = int(state.get("usedIn") or 0) + max(0, d_rx)
                state["usedOut"] = int(state.get("usedOut") or 0) + max(0, d_tx)
                state["lastRx"] = rx
                state["lastTx"] = tx
                state["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            self._traffic = state
            self._save_traffic_locked()
        used_out = int(state["usedOut"])
        remaining = max(0, self._monthly_quota_bytes - used_out)
        pct = round(used_out / self._monthly_quota_bytes * 100, 1) if self._monthly_quota_bytes else 0.0
        return {
            "month": now_month,
            "quotaBytes": self._monthly_quota_bytes,
            "usedOutBytes": used_out,
            "usedInBytes": int(state["usedIn"]),
            "remainingBytes": remaining,
            "usedPercent": pct,
            "updatedAt": state["updatedAt"],
        }

    # ---- 审计（落盘，跨重启保留）----
    def _load_audit(self) -> list[dict[str, Any]]:
        path = self._audit_path
        if path is None:
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return []
        rows = raw.get("items") if isinstance(raw, dict) else raw
        if not isinstance(rows, list):
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            item = {
                "ts": str(row.get("ts") or ""),
                "actor": str(row.get("actor") or ""),
                "action": str(row.get("action") or ""),
                "target": str(row.get("target") or ""),
                "detail": str(row.get("detail") or ""),
            }
            if item["ts"] or item["action"] or item["actor"]:
                out.append(item)
        return out[-AUDIT_CAP:]

    def _save_audit_locked(self) -> None:
        path = self._audit_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps({"version": 1, "items": self._audit},
                                      ensure_ascii=False, indent=2),
                           encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
        except OSError:
            # 审计落盘失败不能影响后台主流程；内存记录仍然可用。
            pass

    def record(self, actor: str, action: str, target: str = "", detail: str = "") -> None:
        """写一条后台操作审计。actor 为登录用户名；不得写入密码/令牌/正文。"""
        item = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "actor": str(actor or "system")[:80],
            "action": str(action or "update")[:32],
            "target": str(target or "")[:160],
            "detail": str(detail or "")[:300],
        }
        with self._audit_lock:
            self._audit.append(item)
            if len(self._audit) > AUDIT_CAP:
                self._audit = self._audit[-AUDIT_CAP:]
            self._save_audit_locked()

    def _record_audit(self, actor: str, action: str, target: str, detail: str) -> None:
        self.record(actor, action, target, detail)

    def audit_log(self, limit: int = 200) -> list[dict[str, Any]]:
        try:
            limit = max(1, min(int(limit), AUDIT_CAP))
        except (TypeError, ValueError):
            limit = 200
        with self._audit_lock:
            return list(reversed(self._audit[-limit:]))

    # ---- 看板 ----
    def overview(self) -> dict[str, Any]:
        mem = _mem()
        disk = shutil.disk_usage("/")
        cores = os.cpu_count() or 1
        idle1, total1 = _cpu_totals()
        time.sleep(NET_SAMPLE_SEC)
        idle2, total2 = _cpu_totals()
        rx2, tx2 = _net_counters()
        cpu_d, idle_d = total2 - total1, idle2 - idle1
        cpu_pct = round(max(0.0, min(100.0, (1 - idle_d / cpu_d) * 100)), 1) if cpu_d > 0 else 0.0
        traffic = self.update_traffic(rx2, tx2)
        return {
            "hostname": os.uname().nodename if hasattr(os, "uname") else "",
            "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "uptimeSec": self._uptime(),
            "cpuCores": cores,
            "cpuPercent": cpu_pct,
            "loadAvg": _loadavg(),
            "memTotal": mem["total"], "memUsed": mem["used"],
            "memAvailable": mem["available"],
            "memPercent": round(mem["used"] / mem["total"] * 100, 1) if mem["total"] else 0.0,
            "diskTotal": disk.total, "diskUsed": disk.used,
            "diskFree": disk.free,
            "diskPercent": round(disk.used / disk.total * 100, 1) if disk.total else 0.0,
            "traffic": traffic,
        }

    @staticmethod
    def _uptime() -> int:
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as f:
                return int(float(f.read().split()[0]))
        except OSError:
            return 0

    # ---- 服务状态 ----
    def _systemctl_show(self, unit: str) -> dict[str, str]:
        fields = ["ActiveState", "SubState", "MainPID", "LoadState",
                  "UnitFileState", "MemoryCurrent"]
        try:
            out = subprocess.run(
                ["systemctl", "show", unit,
                 "--property=" + ",".join(fields)],
                capture_output=True, text=True, timeout=SYSTEMCTL_TIMEOUT)
            if out.returncode != 0:
                return {"ActiveState": "unknown"}
            res: dict[str, str] = {}
            for line in out.stdout.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    res[k] = v.strip()
            return res
        except Exception:
            return {"ActiveState": "unknown"}

    def services(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for unit, meta in SERVICES.items():
            info = self._systemctl_show(unit)
            pid = int(info.get("MainPID") or "0")
            rss = self._pid_rss(pid)
            out.append({
                "unit": unit,
                "display": meta["display"],
                "desc": meta["desc"],
                "canControl": meta["can_control"],
                "active": info.get("ActiveState", "unknown"),
                "subState": info.get("SubState", ""),
                "loadState": info.get("LoadState", ""),
                "unitFileState": info.get("UnitFileState", ""),
                "pid": pid,
                "memoryKb": rss,
            })
        return out

    @staticmethod
    def _pid_rss(pid: int) -> int:
        if pid <= 0:
            return 0
        try:
            for line in _read_lines(f"/proc/{pid}/status"):
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
        except OSError:
            pass
        return 0

    # ---- 控制（仅白名单 can_control）----
    CONTROL_ACTIONS = ("start", "restart", "stop")

    def control(self, unit: str, action: str, actor: str) -> dict[str, Any]:
        meta = SERVICES.get(unit)
        if not meta:
            return {"ok": False, "error": "unit_not_allowed"}
        if not meta["can_control"]:
            return {"ok": False, "error": "unit_readonly",
                    "hint": "该服务为锁定只读项，不允许后台操作"}
        if action not in self.CONTROL_ACTIONS:
            return {"ok": False, "error": "invalid_action"}
        try:
            cmd = ["systemctl", action, unit]
            if hasattr(os, "geteuid") and os.geteuid() != 0:
                # meter-watch 以 ubuntu 运行；生产已配置 NOPASSWD 的 systemctl 权限。
                cmd = ["sudo", "-n"] + cmd
            out = subprocess.run(
                cmd,
                capture_output=True, text=True, timeout=SYSTEMCTL_TIMEOUT)
            ok = out.returncode == 0
            self._record_audit(actor, action, unit,
                               (out.stderr or out.stdout or "").strip()[:200])
            if not ok:
                return {"ok": False, "error": "control_failed",
                        "detail": (out.stderr or out.stdout or "").strip()[:200]}
            time.sleep(0.6)
            return {"ok": True, "action": action, "unit": unit,
                    "state": self._systemctl_show(unit)}
        except Exception as e:  # 超时/权限/缺失均不抛到 HTTP 层
            self._record_audit(actor, action, unit, f"exception: {e}")
            return {"ok": False, "error": "control_exception", "detail": str(e)[:200]}
