# -*- coding: utf-8 -*-
"""
core/cache.py -- 响应缓存 (Decorator / Repository)

在请求转发到上游之前按 (component, model, messages, 关键参数) 做哈希查缓存:
  * 命中直接返回上次响应, 不再消耗免费配额 (对 UnoRouter 这类「每模型 1/min」尤其值钱)
  * TTL 过期自动失效; LRU 上限防止无限增长
  * 落盘到 enh_state/cache_<component>.json, 重启后仍可复用
  * 流式请求不缓存 (SSE 无法整体复用), 由调用方跳过

线程安全, 纯标准库。
"""
import copy
import hashlib
import json
import os
import time
import threading

from .repo import JsonRepo
from .config import cfg
from .events import BUS


class ResponseCache:
    def __init__(self, component, enabled=None, ttl=None, max_entries=None):
        c = cfg()
        self.component = component
        self.enabled = c.cache_enabled(component) if enabled is None else enabled
        self.ttl = int(ttl if ttl is not None else c.cache_ttl())
        self.max_entries = int(max_entries if max_entries is not None else c.cache_max())
        path = os.path.join(c.state_dir(), "cache_%s.json" % component)
        self.repo = JsonRepo(path, {"entries": {}, "hits": 0, "misses": 0, "puts": 0})
        self._lock = threading.RLock()
        self._state = self.repo.read()

    @staticmethod
    def make_key(component, payload):
        """只把影响结果的参数纳入哈希, 忽略 stream / request_id 等无关字段。"""
        model = str(payload.get("model", ""))
        msgs = payload.get("messages") or payload.get("prompt") or ""
        salient = {
            "model": model,
            "messages": msgs,
            "max_tokens": payload.get("max_tokens"),
            "temperature": payload.get("temperature"),
            "top_p": payload.get("top_p"),
            "n": payload.get("n"),
            "size": payload.get("size"),
            # 工具声明必须进 key: 同一段 messages、不同 tools, 上游的回答可能一次
            # 是纯文本、一次是 tool_use。此前 key 不含 tools, 编码 agent 换个工具集
            # 重问会命中上一次的缓存答案 (看起来像"模型不肯调工具")。
            "tools": payload.get("tools"),
            "tool_choice": payload.get("tool_choice"),
        }
        blob = json.dumps(salient, ensure_ascii=False, sort_keys=True, default=str)
        digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]
        return "%s:%s" % (component, digest)

    def get(self, key):
        """返回 (hit: bool, value)。命中时返回深拷贝, 防止调用方污染缓存。"""
        if not self.enabled:
            return False, None
        with self._lock:
            ent = self._state.get("entries", {}).get(key)
            if not ent:
                self._state["misses"] = self._state.get("misses", 0) + 1
                return False, None
            if time.time() - ent.get("ts", 0) > self.ttl:
                self._state["entries"].pop(key, None)
                self._state["misses"] = self._state.get("misses", 0) + 1
                return False, None
            self._state["hits"] = self._state.get("hits", 0) + 1
            BUS.publish("cache.hit", component=self.component, key=key)
            return True, copy.deepcopy(ent.get("value"))

    def put(self, key, value, status=200):
        """只缓存成功响应。"""
        if not self.enabled or status != 200:
            return False
        with self._lock:
            entries = self._state.setdefault("entries", {})
            entries[key] = {"ts": time.time(), "value": copy.deepcopy(value)}
            # LRU: 超限时淘汰最旧的
            if len(entries) > self.max_entries:
                for k in sorted(entries, key=lambda k: entries[k].get("ts", 0))[
                        :len(entries) - self.max_entries]:
                    entries.pop(k, None)
            self._state["puts"] = self._state.get("puts", 0) + 1
            self._persist()
            BUS.publish("cache.put", component=self.component, key=key)
            return True

    def drop(self, key):
        """删除单条缓存。用于「命中但内容不可复用」的场景（如截断响应）。"""
        if not self.enabled:
            return False
        with self._lock:
            if self._state.get("entries", {}).pop(key, None) is None:
                return False
            self._persist()
            return True

    def clear(self):
        with self._lock:
            self._state = {"entries": {}, "hits": 0, "misses": 0, "puts": 0}
            self._persist()
            BUS.publish("cache.clear", component=self.component)

    def stats(self):
        with self._lock:
            s = {k: v for k, v in self._state.items() if k != "entries"}
            s["entries"] = len(self._state.get("entries", {}))
            s["enabled"] = self.enabled
            s["ttl_sec"] = self.ttl
            return s

    def _persist(self):
        self.repo.write(self._state)


_CACHE_POOL = {}
_POOL_LOCK = threading.Lock()


def get_cache(component):
    with _POOL_LOCK:
        if component not in _CACHE_POOL:
            _CACHE_POOL[component] = ResponseCache(component)
        return _CACHE_POOL[component]
