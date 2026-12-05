#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""电表户号 → 房源房号的统一识别规则。

规则由用户给定：
- 6 位纯数字，前两位是座号：01 = 1 座，02 = 2 座；
- 后四位原样作为楼层 + 房号；
- 仅 1 座尾号 64 的特殊房号映射为 43A：
  011064 → 1座1043A（10 楼 64 号实际是 43A）；
- 其余（包括 1 座 63 及以下）保持对应房号，例如 011063 → 1座1063。

这个模块同时被 meter-watch、admin-console 使用，App 端在 MeterModels.swift
里保留同样规则的轻量实现；改规则时必须两边一起改。
"""

from __future__ import annotations

from typing import Any


def format_uid_room(uid: str) -> str:
    """按户号推导房号；无法识别时返回空串。"""
    u = str(uid or "").strip()
    if len(u) != 6 or not u.isdigit() or u[:2] not in ("01", "02"):
        return ""
    tower = "1座" if u[:2] == "01" else "2座"
    floor_and_room = u[2:]
    # 用户特殊规则：只有 1 座、尾号 64 的房间是 43A。
    if u[:2] == "01" and u[-2:] == "64":
        floor_and_room = u[2:4] + "43A"
    return tower + floor_and_room


def normalize_room(uid: str, manual: str = "") -> tuple[str, str, str]:
    """返回 (显示房号, 来源, 自动识别房号)。

    来源：manual（App/后台手填优先）、auto（按户号识别）、none（无法识别）。
    """
    manual = str(manual or "").strip()
    auto = format_uid_room(uid)
    # 旧数据/误操作可能把户号原样写进房号备注；这种情况按未备注处理，
    # 否则推送模板里的“房号”会变成一串户号。
    if manual and manual == str(uid or "").strip() and manual.isdigit():
        manual = ""
    if manual:
        return manual, "manual", auto
    if auto:
        return auto, "auto", auto
    return "", "none", ""


def room_fields(uid: str, manual: str = "") -> dict[str, Any]:
    """给后台/API 输出统一字段，避免每个调用方自己拼。"""
    display, source, auto = normalize_room(uid, manual)
    clean_manual = str(manual or "").strip()
    if clean_manual and clean_manual == str(uid or "").strip() and clean_manual.isdigit():
        clean_manual = ""
    return {
        "room": display,
        "roomDisplay": display,
        "roomAuto": auto,
        "roomManual": clean_manual,
        "roomSource": source,
    }
