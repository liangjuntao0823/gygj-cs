#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""b64 房号识别规则单测：python3 -m unittest -v test_meter_room"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from meter_room import format_uid_room, normalize_room, room_fields  # noqa: E402


class MeterRoomRuleTests(unittest.TestCase):
    def test_format_uid_room(self):
        self.assertEqual(format_uid_room("011064"), "1座1043A")
        self.assertEqual(format_uid_room("011063"), "1座1063")
        self.assertEqual(format_uid_room("011004"), "1座1004")
        self.assertEqual(format_uid_room("021064"), "2座1064")  # 只有 1 座 64 特殊
        self.assertEqual(format_uid_room("012334"), "1座2334")
        self.assertEqual(format_uid_room("abc"), "")
        self.assertEqual(format_uid_room("031064"), "")

    def test_normalize_manual_first(self):
        self.assertEqual(normalize_room("011064", "1座2334上"),
                         ("1座2334上", "manual", "1座1043A"))
        self.assertEqual(normalize_room("011064", ""),
                         ("1座1043A", "auto", "1座1043A"))
        self.assertEqual(normalize_room("abc", "手工房号"),
                         ("手工房号", "manual", ""))

    def test_uid_written_as_room_is_ignored(self):
        self.assertEqual(normalize_room("011064", "011064"),
                         ("1座1043A", "auto", "1座1043A"))

    def test_room_fields_include_manual(self):
        auto = room_fields("011064", "")
        self.assertEqual(auto["room"], "1座1043A")
        self.assertEqual(auto["roomAuto"], "1座1043A")
        self.assertEqual(auto["roomManual"], "")
        self.assertEqual(auto["roomSource"], "auto")
        manual = room_fields("011064", "1座2334上")
        self.assertEqual(manual["room"], "1座2334上")
        self.assertEqual(manual["roomManual"], "1座2334上")
        self.assertEqual(manual["roomSource"], "manual")


if __name__ == "__main__":
    unittest.main()
