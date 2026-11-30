# -*- coding: utf-8 -*-
"""
activity.py -- 跨网关活动追踪 (共享模块)

用途: 给控制面板提供「正在处理什么 + 每一步发生了什么」的实时数据。

设计要点:
  * 纯标准库, 零依赖。
  * 线程安全: 三网关都是多线程 HTTP server, 所有写操作在锁内完成。
  * 线程局部上下文: HTTP 层 (gw_core.http_post_json 等) 不需要知道业务
    request id, 只需读当前线程绑定的活动 id 即可自动把每一次上游调用
    记成一条 step —— 这样"过程记录"是自动的, 不用在每个调用点手写。
  * 内存有上限: 只保留最近 N 条已完成任务, 运行中的任务永不淘汰。
"""

import collections
import itertools
import json
import threading
import time

DEFAULT_CAPACITY = 300      # 最多保留多少条已完成活动
MAX_STEPS = 80              # 单条活动最多记多少步
MAX_DETAIL = 600            # 单条 detail 最大字符数
MAX_RUNNING_STALE = 600     # running 超过此秒数视为「疑似卡死/失联」(供前端区分显式)


def _short(v, limit=MAX_DETAIL):
    """把任意对象压成一段短文本, 供前端直接展示。"""
    if v is None:
        return None
    if isinstance(v, bytes):
        try:
            v = v.decode("utf-8", "replace")
        except Exception:
            v = repr(v)
    if not isinstance(v, str):
        try:
            v = json.dumps(v, ensure_ascii=False)
        except Exception:
            v = str(v)
    v = " ".join(v.split())
    if len(v) > limit:
        v = v[:limit] + " ..."
    return v


def _epath(url):
    """https://api.foo.com/v1/chat/completions -> api.foo.com/v1/chat/completions"""
    if not url:
        return ""
    s = str(url)
    for scheme in ("https://", "http://"):
        if s.startswith(scheme):
            s = s[len(scheme):]
            break
    return s


def extract_attempt_keys(attempts):
    """从 attempts 列表提取 key 标识 (member_key), 去重保序。

    兼容 dict{member}/tuple(mk,status,...)/str 三种元素。只返回形如
    'group::model' 或 'group::model::key_id' 的标识, 不含明文密钥。
    """
    out = []
    seen = set()
    for a in (attempts or []):
        key = None
        if isinstance(a, dict):
            key = a.get("member") or a.get("key") or a.get("mk")
        elif isinstance(a, (tuple, list)) and a:
            key = a[0]
        elif isinstance(a, str):
            key = a
        if not key or not isinstance(key, str):
            continue
        key = _short(key, 120)
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


class ActivityLog(object):
    """一个网关进程一份。"""

    def __init__(self, service="", capacity=DEFAULT_CAPACITY):
        self.service = service
        self.capacity = capacity
        self._lock = threading.Lock()
        self._seq = itertools.count(1)
        self._items = collections.OrderedDict()   # id -> rec (有序, 便于淘汰)
        self._ctx = threading.local()              # 当前线程正在处理的活动 id
        self._counters = {"total": 0, "success": 0, "failed": 0}

    # ---------------------------------------------------------------- 生命周期
    def start(self, kind, title, **kw):
        """开始一条活动。返回 id, 并把它绑定到当前线程。"""
        aid = "%s%05d" % ((kind or "task")[:3].upper(), next(self._seq))
        now = time.time()
        rec = {
            "id": aid,
            "kind": kind or "task",
            "title": _short(title, 200) or "",
            "service": self.service,
            "state": "running",
            "ts_start": now,
            "ts_end": None,
            "elapsed": 0.0,
            "attempts": 0,
            "steps": [],
        }
        for k, v in (kw or {}).items():
            if v is None:
                continue
            rec[k] = _short(v, 200) if isinstance(v, str) else v
        with self._lock:
            self._items[aid] = rec
            self._counters["total"] += 1
        self._ctx.id = aid
        return aid

    def relabel(self, aid, title):
        """更新一条活动的标题 (例如: 任务开始时只知道请求模型, 完成后改成
        实际出图的模型缩写 + 模型名, 方便在面板里一眼区分是哪个模型生成的)。"""
        if not aid:
            return
        with self._lock:
            rec = self._items.get(aid)
            if rec is None:
                return
            rec["title"] = _short(title, 200) or rec["title"]

    def bind(self, aid):
        """把已有活动绑到当前线程 (轮询线程等场景)。"""
        self._ctx.id = aid

    def current(self):
        return getattr(self._ctx, "id", None)

    def step(self, aid, label, status="info", detail=None, **kw):
        """追加一条过程记录。status: attempt / ok / fail / info。"""
        if not aid:
            return None
        entry = {
            "ts": time.time(),
            "label": _short(label, 200) or "",
            "status": status or "info",
        }
        d = _short(detail)
        if d:
            entry["detail"] = d
        for k, v in (kw or {}).items():
            if v is None:
                continue
            entry[k] = _short(v, 120) if isinstance(v, str) else v
        with self._lock:
            rec = self._items.get(aid)
            if rec is None:
                return None
            if status == "attempt":
                rec["attempts"] += 1
            rec["steps"].append(entry)
            if len(rec["steps"]) > MAX_STEPS:
                del rec["steps"][:len(rec["steps"]) - MAX_STEPS]
        return entry

    def finish(self, aid, state="success", **kw):
        """结束一条活动。state: success / failed / cancelled。"""
        if not aid:
            return
        now = time.time()
        with self._lock:
            rec = self._items.get(aid)
            if rec is None:
                return
            rec["state"] = state
            rec["ts_end"] = now
            rec["elapsed"] = round(now - rec["ts_start"], 3)
            for k, v in (kw or {}).items():
                if v is None:
                    continue
                rec[k] = _short(v, 300) if isinstance(v, str) else v
            if state in ("success", "failed"):
                self._counters[state] = self._counters.get(state, 0) + 1
            self._prune_locked()
        if getattr(self._ctx, "id", None) == aid:
            self._ctx.id = None

    def finish_with_keys(self, aid, state="success", attempts=None, **kw):
        """finish 的增强版: 从 attempts 列表提取尝试过的 key 列表。

        attempts 兼容三种元素:
          * dict  {"member": "g::m::kid", ...}   (image/video/llm 错误详情)
          * tuple ("g::m::kid", status, body)    (llm attempts_log)
          * str   "g::m::kid"
        同时把 "使用 key" 归一到 rec["served_by"] (成功) 或 rec["tried_keys"] (失败)。
        key 是凭证槽位标识, 不含明文, 可安全展示。
        """
        keys = extract_attempt_keys(attempts)
        if keys:
            if state == "success" and not kw.get("served_by"):
                kw["served_by"] = keys[-1]
            elif state != "success":
                kw["tried_keys"] = keys[:20]   # 上限, 避免详情页过长
        return self.finish(aid, state, **kw)

    def trace(self, url, method="POST", note=None, key=None):
        """实例方法形式的 trace_call, 便于网关里写 ACT.trace(url, key=mk)。"""
        return trace_call(self, url, method, note, key)

    # ---------------------------------------------------------------- 查询
    def _prune_locked(self):
        """超出容量时淘汰最老的已完成任务, 运行中的永不淘汰。"""
        if len(self._items) <= self.capacity:
            return
        victims = [k for k, v in self._items.items() if v["state"] != "running"]
        for k in victims[:max(0, len(self._items) - self.capacity)]:
            self._items.pop(k, None)

    def get(self, aid):
        with self._lock:
            rec = self._items.get(aid)
            return dict(rec) if rec else None

    def snapshot(self, limit=80):
        """控制面板用的数据: 运行中 + 最近完成 + 计数。"""
        now = time.time()
        with self._lock:
            running, done = [], []
            for rec in self._items.values():
                item = dict(rec)
                item["steps"] = list(rec["steps"])
                if rec["state"] == "running":
                    item["elapsed"] = round(now - rec["ts_start"], 3)
                    item["stale"] = (now - rec["ts_start"]) > MAX_RUNNING_STALE
                if rec["state"] == "running":
                    running.append(item)
                else:
                    done.append(item)
            counters = dict(self._counters)
            counters["running"] = len(running)
        done.sort(key=lambda x: (x.get("ts_end") or 0), reverse=True)
        return {
            "service": self.service,
            "ts": now,
            "running": running,
            "recent": done[:limit],
            "counters": counters,
        }


# ---------------------------------------------------------------- HTTP 层钩子
def trace_call(act, url, method="POST", note=None, key=None):
    """
    在 HTTP 调用点使用, 自动记录一次上游往返。

    用法:
        _t = trace_call(ACT, url, "POST", key=mk)
        status, body, hdrs = gw_core.http_post_json(...)
        _t.done(status, body)

    key 是凭证槽位标识 (group::model::key_id), 不含明文, 会随 step 一起展示,
    这样"进行中"的任务也能看到每次尝试用的是哪个 Key。
    当前线程没有绑定活动时, 所有操作都是空操作 (开销可忽略)。
    """
    return _Trace(act, url, method, note, key)


class _Trace(object):
    __slots__ = ("act", "aid", "t0", "label", "key")

    def __init__(self, act, url, method, note, key=None):
        self.act = act
        self.aid = act.current() if act else None
        self.t0 = time.time()
        self.key = _short(key, 120) if isinstance(key, str) else (key or None)
        self.label = "%s %s" % (method, _epath(url))
        if self.aid and note:
            self.label = "%s [%s]" % (self.label, _short(note, 60))
        if self.aid:
            self.act.step(self.aid, self.label, status="attempt",
                          key=self.key, member=self.key)

    def done(self, status, body=None, **kw):
        if not self.aid:
            return
        ms = int((time.time() - self.t0) * 1000)
        ok = (status == 200)
        kw.setdefault("key", self.key)
        self.act.step(
            self.aid,
            "HTTP %s (%dms)" % (status, ms),
            status="ok" if ok else "fail",
            detail=_short(body, 300) if not ok else None,
            ms=ms,
            **kw
        )
