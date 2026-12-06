#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""quota_ledger - 每日额度/限流事件账本
=====================================
记录「哪一天、哪个组、被上游 429 / 额度耗尽 / 组饱和」各打了多少次, 供控制面板
画最近 7 天的热力格, 用来回答"这周到底哪组在耗额度"。

写盘策略: 事件只改内存字典, 距上次落盘超过 FLUSH_SEC 秒或累计超过 FLUSH_EVENTS
条才真正写一次文件 —— 请求热路径上不能做 IO。进程退出前可调 flush(force=True)。

数据落在 <项目根>/enh_state/quota-daily.json, 结构:
  {"2026-12-07": {"novai": {"rl": 3, "quota": 1, "sat": 0}}, ...}
只保留最近 KEEP_DAYS 天。
"""

import json
import os
import threading
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.environ.get("EG_QUOTA_LEDGER") or os.path.join(
    BASE, "enh_state", "quota-daily.json")
KEEP_DAYS = 14
FLUSH_SEC = 10.0
FLUSH_EVENTS = 20

KINDS = ("rl", "quota", "sat")

_lock = threading.Lock()
_days = {}
_loaded = False
_dirty = 0
_last_flush = 0.0


def _today():
    return time.strftime("%Y-%m-%d", time.localtime())


def _load_locked():
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        with open(PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            _days.update({k: v for k, v in d.items() if isinstance(v, dict)})
    except Exception:
        pass


def _prune_locked():
    # 日期字符串可直接比较, 保留最近 KEEP_DAYS 天
    if len(_days) <= KEEP_DAYS:
        return
    for k in sorted(_days.keys())[:-KEEP_DAYS]:
        _days.pop(k, None)


def _flush_locked():
    global _dirty, _last_flush
    try:
        os.makedirs(os.path.dirname(PATH), exist_ok=True)
        tmp = PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_days, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, PATH)
        _dirty = 0
        _last_flush = time.time()
    except Exception:
        pass


def bump(kind, group, n=1):
    """记一次事件。kind 取 KINDS 之一, group 是配置里的组名。永不抛异常。

    组名里带 test 的是自测夹具造的假组 (p7 之类会直接 import 网关), 不能让它写进
    真实账本 —— 否则面板上会多出几条不存在的事件。
    """
    if not group:
        return
    if "test" in str(group).lower():
        return
    global _dirty
    try:
        with _lock:
            _load_locked()
            day = _days.setdefault(_today(), {})
            slot = day.setdefault(str(group), {})
            slot[kind] = int(slot.get(kind, 0)) + int(n)
            _dirty += 1
            if _dirty >= FLUSH_EVENTS or time.time() - _last_flush >= FLUSH_SEC:
                _flush_locked()
    except Exception:
        pass


def flush(force=False):
    """把内存里的计数落盘。force=False 时仍会受节流约束。"""
    global _dirty
    try:
        with _lock:
            _load_locked()
            if force or _dirty:
                _flush_locked()
    except Exception:
        pass


def snapshot(days=7):
    """最近 days 天(含今天)按日期倒序返回, 缺失日期补空。"""
    try:
        with _lock:
            _load_locked()
            out = []
            today = time.time()
            for i in range(max(1, int(days))):
                d = time.strftime("%Y-%m-%d", time.localtime(today - i * 86400))
                groups = _days.get(d) or {}
                totals = {k: sum(int(g.get(k, 0) or 0) for g in groups.values())
                          for k in KINDS}
                totals["all"] = sum(totals.values())
                out.append({"date": d, "groups": groups, "totals": totals})
            return out
    except Exception:
        return []


if __name__ == "__main__":
    print(json.dumps(snapshot(7), ensure_ascii=False, indent=2))