# -*- coding: utf-8 -*-
"""
core/events.py -- 轻量事件总线 (Observer 模式)

增强层把「协议转换 / 缓存命中 / fusion 扇出 / 端口解析」等事件发布到总线,
面板与日志订阅即可, 不需要各网关互相 import, 实现可观测性解耦。
"""
import time
import threading
from collections import deque


class EventBus:
    def __init__(self, capacity=300):
        self._subs = {}
        self._history = deque(maxlen=capacity)
        self._lock = threading.Lock()
        self._counters = {}

    def subscribe(self, event, fn):
        with self._lock:
            self._subs.setdefault(event, []).append(fn)

    def publish(self, event, **data):
        rec = {"ts": time.time(), "event": event}
        rec.update(data)
        with self._lock:
            self._history.append(rec)
            self._counters[event] = self._counters.get(event, 0) + 1
            subs = list(self._subs.get(event, [])) + list(self._subs.get("*", []))
        for fn in subs:
            try:
                fn(rec)
            except Exception:
                pass
        return rec

    def history(self, limit=100, event=None):
        with self._lock:
            items = list(self._history)
        if event:
            items = [x for x in items if x.get("event") == event]
        return items[-limit:]

    def counters(self):
        with self._lock:
            return dict(self._counters)


BUS = EventBus()
