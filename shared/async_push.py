# -*- coding: utf-8 -*-
"""
shared/async_push.py -- 异步任务 + 主动回调推送 (图片 / 视频网关共用)
=====================================================================
解决的问题
----------
调用方（如 shuohao-studio webapp）对出图的等待窗口是 180s，而网关的
`request_timeout_sec` 是 660s。图往往在 180s 之后才出来：产物照样落在
outputs/images/ 里，但连接早断了 —— 「生成了却回传不去」。

本模块给网关补一条**异步 + 主动推送**通道：

    POST /v1/images/generations
      {..., "task_id":"shot-042", "sync_callback_url":"http://127.0.0.1:8765/api/eg/cb",
            "sync_callback_token":"xxx", "mode":"auto", "max_sync_seconds":120}
    -> 200  同步出图（老行为，逐字节不变）
    -> 202  {"task_id":"shot-042","status":"queued","poll_url":"/v1/tasks/shot-042"}
            出图完成后网关主动 POST 回调，图片以 base64 内嵌在 body 里。

设计约束（都踩过坑）
--------------------
1. **不带 sync_callback_url 时零副作用**：请求体、响应体、缓存键全部与改前一致。
2. **回调字段必须在进 Pipeline 之前剥掉**：这三个是网关自用的控制字段，不是出图参数 ——
   留着会混进上游 fwd / 审计日志，也会让 handle_image 把 task_id 当业务字段处理。
   （core/cache.py::make_key 是白名单实现，本身不受影响；自测 A6 已钉住这一点。）
3. **token 只放 header**（Authorization: Bearer / X-EG-Callback-Token），
   不写进 body、不进日志、不回显。
4. **同一 task 只成功推一次**：落盘记录里 push.state 由 pending→pushing→pushed，
   pushed 之后任何路径都不再重推；只有非 2xx 才按退避重试。
5. **任务记录落盘**（enh_state/async-tasks/<id>.json）：进程重启后
   - 已完成但没推成功的能补推；
   - GET /v1/tasks/<id> 仍能取到结果。
   记录里**不存 base64**，推送/查询时按 local_path 现读，避免磁盘被撑爆。

零第三方依赖（纯标准库），与网关其余部分一致。
"""

import base64
import hashlib
import heapq
import ipaddress
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

# ---------------------------------------------------------------- 默认配置
DEFAULTS = {
    "enabled": True,
    # 同步预算：估时 <= 它就同步返回 200，否则 202 + 后台 worker
    "sync_budget_sec": 45,
    # 预算上限：调用方传 max_sync_seconds 也不能超过这个（防止有人传 9999 把网关拖死）
    "sync_budget_cap_sec": 300,
    # 冷启动（没有任何历史耗时样本）时的估时秒数：宁可异步，别让调用方白等
    "bootstrap_estimate_sec": 90,
    # 返回 202 时给的预计完成秒数（仅展示用）
    "eta_default_sec": 90,
    # 回调失败退避（秒）：共 len(retry_seconds) 次重试，之后 gave_up
    "retry_seconds": [1, 5, 15, 60],
    "push_timeout_sec": 30,
    # 0 = 不限制内嵌体积（图片一律 base64）；>0 时超限改推 local_path 元数据并标 inline=false
    "max_inline_bytes": 0,
    # 结果在 /v1/tasks 与磁盘上保留多久
    "poll_ttl_hours": 24,
    # 本机场景默认允许回调到 127.0.0.1 / 内网；置 false 则只接受公网地址（防 SSRF）
    "allow_private_callback": True,
}

TERMINAL = ("succeeded", "failed")


def load_cfg(gw_cfg):
    """从网关配置里取 async_callback 段并补默认值（缺段 = 全默认，行为可用）。"""
    raw = (gw_cfg or {}).get("async_callback") or {}
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in raw.items() if v is not None})
    return cfg


# ---------------------------------------------------------------- 请求字段
# 图片: mode 就是「投递模式」(图片没有自己的 mode 语义), 可以一并剥掉。
CALLBACK_FIELDS = ("task_id", "sync_callback_url", "sync_callback_token",
                   "mode", "max_sync_seconds")

# 视频: mode 是「生成模式」(text / keyframe / reference), 千万不能剥 ——
# 剥了调用方点名的 keyframe/reference 就被隐式推断顶掉。投递模式统一走 delivery。
VIDEO_CALLBACK_FIELDS = ("task_id", "sync_callback_url", "sync_callback_token",
                         "delivery", "max_sync_seconds")

DELIVERY_VALUES = ("auto", "sync", "async")


def normalize_delivery(value, default="auto"):
    v = str(value or "").strip().lower()
    return v if v in DELIVERY_VALUES else default


def parse_request(payload, allow_private=True, video=False):
    """
    解析请求里的异步/回调字段。返回 None 表示「这不是一次异步请求」。
    返回 dict: {task_id, url, token, mode, max_sync_seconds}

    video=True 时投递模式读 `delivery`（`mode` 留给生成模式）。
    """
    p = payload if isinstance(payload, dict) else {}
    url = str(p.get("sync_callback_url") or "").strip()
    if not url:
        return None
    ok, why = _check_callback_url(url, allow_private)
    if not ok:
        return {"error": why}
    mode = normalize_delivery(p.get("delivery") if video else p.get("mode"))
    mss = p.get("max_sync_seconds")
    try:
        mss = int(mss) if mss not in (None, "", False) else None
    except Exception:
        mss = None
    if mss is not None and mss <= 0:
        mss = None
    return {
        "task_id": str(p.get("task_id") or "").strip()[:128] or None,
        "url": url,
        "token": str(p.get("sync_callback_token") or "").strip() or None,
        "mode": mode,
        "max_sync_seconds": mss,
    }


def _check_callback_url(url, allow_private=True):
    try:
        u = urllib.parse.urlsplit(url)
    except Exception as e:
        return False, "sync_callback_url 无法解析: %s" % e
    if u.scheme not in ("http", "https"):
        return False, "sync_callback_url 只支持 http/https"
    if not u.netloc:
        return False, "sync_callback_url 缺少主机名"
    if allow_private:
        return True, ""
    host = (u.hostname or "").strip("[]")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return False, "sync_callback_url 指向内网/回环地址，已被 allow_private_callback=false 拒绝"
    except ValueError:
        # 不是 IP 字面量：localhost 之类显式拦，其余交给 DNS（不做阻塞解析）
        if host.lower() in ("localhost", ""):
            return False, "sync_callback_url 指向 localhost，已被允许策略拒绝"
    return True, ""


def strip_fields(payload, fields=None):
    """剥掉控制字段（必须在进 Pipeline / 送上游之前调用）。

    fields 默认 CALLBACK_FIELDS（图片口径）。视频要传 VIDEO_CALLBACK_FIELDS，
    否则会把生成模式 mode 一起剥掉。
    """
    if not isinstance(payload, dict):
        return payload
    fields = fields or CALLBACK_FIELDS
    if not any(k in payload for k in fields):
        return payload
    out = {k: v for k, v in payload.items() if k not in fields}
    return out


def gen_id(prefix="img"):
    return "%s_%s" % (prefix, uuid.uuid4().hex[:16])


# ---------------------------------------------------------------- 同步/异步判定
class LatencyBook:
    """
    按「模型名」学近期成功调用的耗时（最近 20 次），用于估时。
    只统计成功调用的 cost_sec，失败/超时不会把估时压低。
    """

    def __init__(self, path, keep=20):
        self.path = path
        self.keep = keep
        self._lock = threading.Lock()
        self._data = {}
        self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                self._data = {k: [float(x) for x in v if isinstance(x, (int, float))][-self.keep:]
                              for k, v in d.items() if isinstance(v, list)}
        except Exception:
            self._data = {}

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except Exception:
            pass          # 统计写不进去绝不影响出图

    def observe(self, model, sec):
        if not model or not isinstance(sec, (int, float)) or sec <= 0:
            return
        with self._lock:
            arr = self._data.setdefault(str(model), [])
            arr.append(float(sec))
            if len(arr) > self.keep:
                del arr[:-self.keep]
            self._save()

    def p50(self, model):
        with self._lock:
            arr = sorted(self._data.get(str(model)) or [])
        if not arr:
            return None
        return arr[len(arr) // 2]

    def samples(self, model):
        with self._lock:
            return len(self._data.get(str(model)) or [])

    def global_p50(self):
        with self._lock:
            allv = sorted(v for arr in self._data.values() for v in arr)
        if not allv:
            return None
        return allv[len(allv) // 2]


def estimate_seconds(latency, model, cfg):
    """估时：模型 p50*1.3 > 全局 p50*1.3 > 冷启动默认。"""
    p = latency.p50(model) if (model and latency) else None
    if p is None and latency:
        p = latency.global_p50()
    if p is None:
        return float(cfg.get("bootstrap_estimate_sec") or 90)
    return round(float(p) * 1.3, 1)


def sync_budget(spec, cfg):
    """本次请求允许的同步窗口：调用方 max_sync_seconds 可以压小/放大，但有上限。"""
    cap = float(cfg.get("sync_budget_cap_sec") or 300)
    base = float(cfg.get("sync_budget_sec") or 45)
    want = spec.get("max_sync_seconds")
    return min(float(want) if want else base, cap)


def decide(spec, latency, model, cfg):
    """返回 ("sync"|"async", eta_seconds)。"""
    est = estimate_seconds(latency, model, cfg)
    if spec.get("mode") == "async":
        return "async", est
    if spec.get("mode") == "sync":
        return "sync", est
    budget = sync_budget(spec, cfg)
    return ("sync" if est <= budget else "async"), est


# ---------------------------------------------------------------- 任务存储
class TaskStore:
    """一条任务一个 JSON 文件，原子写。够小够直观，重启可读。"""

    def __init__(self, dir_path, ttl_hours=24):
        self.dir = os.path.abspath(dir_path)
        self.ttl = float(ttl_hours) * 3600
        self._lock = threading.RLock()
        try:
            os.makedirs(self.dir, exist_ok=True)
        except Exception:
            pass

    def _path(self, tid):
        safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in str(tid))
        return os.path.join(self.dir, safe + ".json")

    def get(self, tid):
        with self._lock:
            try:
                with open(self._path(tid), "r", encoding="utf-8") as f:
                    d = json.load(f)
                return d if isinstance(d, dict) else None
            except Exception:
                return None

    def save(self, rec):
        if not isinstance(rec, dict) or not rec.get("task_id"):
            return None
        rec["updated_at"] = int(time.time())
        with self._lock:
            p = self._path(rec["task_id"])
            tmp = p + ".tmp"
            try:
                os.makedirs(self.dir, exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(rec, f, ensure_ascii=False)
                os.replace(tmp, p)
            except Exception:
                pass
            return rec

    def update(self, tid, **kw):
        with self._lock:
            rec = self.get(tid)
            if not rec:
                return None
            rec.update(kw)
            return self.save(rec)

    def create(self, tid, kind, **kw):
        now = int(time.time())
        rec = {
            "task_id": tid,
            "kind": kind,                       # image / video
            "status": "queued",
            "object": "%s.task" % kind,
            "created_at": now,
            "started_at": None,
            "finished_at": None,
            "updated_at": now,
            "model": None,
            "requested_model": None,
            "eta_seconds": None,
            "callback": {"url": "", "token": None},
            "result": None,                     # 结果摘要（不含 base64）
            "error": None,
            "push": {"state": "pending", "attempts": 0,
                     "last_error": "", "last_at": 0, "pushed_at": None},
        }
        rec.update(kw or {})
        return self.save(rec)

    def list(self, limit=100, status=None):
        out = []
        with self._lock:
            try:
                names = [n for n in os.listdir(self.dir) if n.endswith(".json")]
            except Exception:
                return out
        for n in names:
            try:
                with open(os.path.join(self.dir, n), "r", encoding="utf-8") as f:
                    d = json.load(f)
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            if status and d.get("status") != status:
                continue
            out.append(d)
        out.sort(key=lambda d: d.get("created_at") or 0, reverse=True)
        return out[:limit]

    def purge(self):
        """清掉过期记录（终态 + 超过 TTL + 不再待推送）。返回删除条数。"""
        now = time.time()
        n = 0
        try:
            names = [x for x in os.listdir(self.dir) if x.endswith(".json")]
        except Exception:
            return 0
        for name in names:
            p = os.path.join(self.dir, name)
            try:
                if now - os.path.getmtime(p) < self.ttl:
                    continue
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if d.get("status") not in TERMINAL:
                    continue
                # 待推送/正在推的记录先留着（补推要用），但卡住超过 2×TTL 的一律回收，
                # 否则一次崩溃就会留下永远删不掉的僵尸记录。文件 mtime 每次写入都会刷新，
                # 所以真正在重试的记录不会被误删。
                if (d.get("push") or {}).get("state") in ("pending", "pushing"):
                    if now - os.path.getmtime(p) < self.ttl * 2:
                        continue
                os.remove(p)
                n += 1
            except Exception:
                continue
        return n


# ---------------------------------------------------------------- 回调 body
_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
         ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
         ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime"}


def _mime_of(path):
    return _MIME.get(os.path.splitext(str(path))[1].lower(), "application/octet-stream")


def encode_files(paths, max_inline_bytes=0):
    """
    把落盘文件读成 base64。返回 (items, total_bytes, inline)
    inline=False 表示总体积超过 max_inline_bytes，调用方应改用 local_path。
    """
    items = []
    total = 0
    for i, p in enumerate(paths or []):
        try:
            with open(p, "rb") as f:
                raw = f.read()
        except Exception as e:
            items.append({"index": i, "error": "读取失败: %s" % str(e)[:120],
                          "local_path": str(p)})
            continue
        total += len(raw)
        items.append({"index": i, "mime": _mime_of(p), "bytes": len(raw),
                      "sha256": _sha256(raw), "b64": base64.b64encode(raw).decode("ascii"),
                      "local_path": str(p)})
    limit = int(max_inline_bytes or 0)
    inline = not (limit > 0 and total > limit)
    if not inline:
        for it in items:
            it.pop("b64", None)
    return items, total, inline


def _sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def build_callback_body(rec, cfg=None):
    """按任务记录组装回调 / 查询响应的 body（base64 现读，不入库）。"""
    cfg = cfg or {}
    res = rec.get("result") or {}
    kind = rec.get("kind") or "image"
    out = {
        "object": "%s.callback" % kind,
        "task_id": rec.get("task_id"),
        "status": rec.get("status"),
        "model": rec.get("model"),
        "requested_model": rec.get("requested_model"),
        "cost_sec": res.get("cost_sec"),
        "created_at": rec.get("created_at"),
        "finished_at": rec.get("finished_at"),
        "error": rec.get("error"),
        "gateway": res.get("gateway") or {},
    }
    if kind == "image":
        items, total, inline = encode_files(res.get("paths") or [],
                                           cfg.get("max_inline_bytes", 0))
        out["inline"] = inline
        out["total_bytes"] = total
        out["images"] = items
        # 单图额外给一份 image_b64，符合调用方「image 直接可用」的预期
        if len(items) == 1 and items[0].get("b64"):
            out["image_b64"] = items[0]["b64"]
        out["size"] = res.get("size")
        out["saved"] = res.get("saved") or []
    else:
        v = dict(res.get("video") or {})
        out["video"] = v
        out["inline"] = bool(v.get("b64"))
    return out


def public_task(rec, cfg=None):
    """GET /v1/tasks/<id> 与 202 响应共用的对外视图。"""
    cfg = cfg or {}
    if not rec:
        return None
    view = {
        "id": rec.get("task_id"),
        "task_id": rec.get("task_id"),
        "object": rec.get("object") or ("%s.task" % (rec.get("kind") or "image")),
        "status": rec.get("status"),
        "model": rec.get("model"),
        "requested_model": rec.get("requested_model"),
        "created_at": rec.get("created_at"),
        "started_at": rec.get("started_at"),
        "finished_at": rec.get("finished_at"),
        "eta_seconds": rec.get("eta_seconds"),
        "error": rec.get("error"),
        "push": {k: (rec.get("push") or {}).get(k)
                 for k in ("state", "attempts", "pushed_at")},
    }
    if rec.get("status") in TERMINAL and rec.get("result"):
        view["result"] = build_callback_body(rec, cfg)
    return view


# ---------------------------------------------------------------- 推送
def push_once(url, token, body, timeout=30, attempt=1):
    """
    发一次回调 POST。返回 (ok, status_code, err)。
    只有 2xx 才算成功；其余（含连接失败）交给上层退避重试。
    """
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    req.add_header("X-EG-Task-Id", str(body.get("task_id") or ""))
    req.add_header("X-EG-Callback-Attempt", str(attempt))
    if token:
        req.add_header("Authorization", "Bearer " + str(token))
        req.add_header("X-EG-Callback-Token", str(token))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = getattr(resp, "status", 200)
            try:
                resp.read(4096)
            except Exception:
                pass
            return (200 <= code < 300), code, ""
    except urllib.error.HTTPError as e:
        try:
            snippet = e.read(300).decode("utf-8", "replace")
        except Exception:
            snippet = ""
        return False, getattr(e, "code", 0), ("HTTP %s %s" % (getattr(e, "code", "?"), snippet))[:300]
    except Exception as e:
        return False, 0, str(e)[:300]


class Pusher:
    """
    单线程推送器（带 due-time 小顶堆）：worker 出图后只 submit(tid) 就返回,
    重试退避不会阻塞出图线程，也不会让一朵慢回调拖住别的任务。
    """

    def __init__(self, store, cfg, log=None):
        self.store = store
        self.cfg = cfg or DEFAULTS
        self.log = log
        self._heap = []
        self._cond = threading.Condition()
        self._thread = None
        self._stop = False

    def _ensure(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="eg-async-pusher", daemon=True)
        self._thread.start()

    def submit(self, tid, delay=0):
        self._ensure()
        with self._cond:
            heapq.heappush(self._heap, (time.time() + max(0, delay), str(tid)))
            self._cond.notify_all()

    def _run(self):
        while not self._stop:
            tid = None
            with self._cond:
                while not self._stop:
                    now = time.time()
                    if not self._heap:
                        self._cond.wait(timeout=5)
                        continue
                    due, cand = self._heap[0]
                    if due <= now:
                        heapq.heappop(self._heap)
                        tid = cand
                        break
                    self._cond.wait(timeout=min(1.0, max(0.05, due - now)))
            if tid:
                try:
                    self._push_one(tid)
                except Exception as e:
                    self._log("回调推送异常 task=%s: %s", tid, e)

    def _log(self, fmt, *a):
        if self.log:
            try:
                self.log(fmt, *a)
            except Exception:
                pass

    def _push_one(self, tid):
        rec = self.store.get(tid)
        if not rec:
            return
        push = rec.get("push") or {}
        if push.get("state") in ("pushed", "gave_up", "skipped"):
            return                      # 幂等：终态不再推
        if rec.get("status") not in TERMINAL:
            return
        url = ((rec.get("callback") or {}).get("url") or "").strip()
        if not url:
            self.store.update(tid, push=dict(push, state="skipped", last_error="no callback url"))
            return
        attempts = int(push.get("attempts") or 0) + 1
        self.store.update(tid, push=dict(push, state="pushing", attempts=attempts,
                                        last_at=int(time.time())))
        body = build_callback_body(rec, self.cfg)
        body["attempt"] = attempts
        ok, code, err = push_once(url, (rec.get("callback") or {}).get("token"),
                                 body, timeout=float(self.cfg.get("push_timeout_sec") or 30),
                                 attempt=attempts)
        push = (self.store.get(tid) or {}).get("push") or {}
        if ok:
            self.store.update(tid, push=dict(push, state="pushed", last_error="",
                                             pushed_at=int(time.time())))
            self._log("回调成功 task=%s -> %s (HTTP %s, 第 %d 次)", tid, url, code, attempts)
            return
        retries = list(self.cfg.get("retry_seconds") or [])
        if attempts <= len(retries):
            delay = retries[attempts - 1]
            self.store.update(tid, push=dict(push, state="pending", last_error=err))
            self._log("回调失败 task=%s (HTTP %s %s)，%ss 后第 %d 次重试",
                      tid, code, err, delay, attempts + 1)
            self.submit(tid, delay=delay)
            return
        self.store.update(tid, push=dict(push, state="gave_up", last_error=err))
        self._log("回调放弃 task=%s（已试 %d 次）: %s", tid, attempts, err)


def resume_pending(store, pusher, log=None):
    """进程重启后，把「已完成但没推成功」的任务重新排进推送队列。"""
    n = 0
    for rec in store.list(limit=5000):
        if rec.get("status") not in TERMINAL:
            continue
        if (rec.get("push") or {}).get("state") not in ("pending", "pushing"):
            continue
        if not ((rec.get("callback") or {}).get("url")):
            continue
        pusher.submit(rec["task_id"])
        n += 1
    if n and log:
        try:
            log("恢复 %d 条未完成回调推送", n)
        except Exception:
            pass
    return n
