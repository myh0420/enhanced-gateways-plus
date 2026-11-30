#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自测: 异步任务 + 主动回调推送 (P10)  -- 2026-11-25
=================================================
完全离线、可重复:
  * 不起真实上游: 图片网关的 handle_image 被替换成「睡一会儿 + 写一个假 PNG」
  * 不碰线上 8798/8799: 用模块自己的 Handler 在 0 端口起一个临时实例
  * 不污染真实 enh_state: 模块的 _EG_ROOT 重定向到临时目录
  * 回调端是本进程里的假 HTTP 服务, 会记录 header / body / 次数

覆盖:
  A 通用能力 (shared/async_push.py): 字段解析/剥离、同步异步判定与预算夹逼、
    耗时簿持久化、任务存储原子写与 TTL、回调 body 组装(base64/sha256/inline 上限)、
    重试退避与放弃、幂等不重推、重启补推
  B 图片网关路由: 不带字段的同步路径不变、mode=async 立刻 202、回调只推一次、
    回调 token 头、base64 与落盘字节一致、task_id 幂等重放、参数不同 409、
    GET /v1/tasks 兜底、回调字段不透传 handle_image
  C 视频网关出口: 默认关闭时零副作用、开启后推元数据(不内嵌)、重复终态不重推
  D 视频轮询失败落地: 上游报错立刻 failed + 触发出口、在跑的不动、已收尾的不覆盖

用法: python tests/selftest_p10_async_callback.py
"""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "shared"))
sys.path.insert(0, ROOT)

import async_push as AP

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    line = ("PASS " if cond else "FAIL ") + name
    if not cond and detail:
        line += "   <- " + str(detail)[:300]
    print(line)


def hget(headers, name):
    """HTTP 头大小写不敏感（urllib 会把 X-EG-Task-Id 规整成 X-eg-task-id）。"""
    for k, v in (headers or {}).items():
        if str(k).lower() == name.lower():
            return v
    return None


def load_mod(name, rel):
    path = os.path.join(ROOT, rel)
    d = os.path.dirname(path)
    if d not in sys.path:
        sys.path.insert(0, d)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- 假回调端
class CallbackSrv(BaseHTTPRequestHandler):
    calls = []
    fail_times = 0
    lock = threading.Lock()

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = {"_raw": raw[:80].decode("utf-8", "replace")}
        rec = {"path": self.path, "headers": dict(self.headers),
               "body": body, "at": time.time()}
        with CallbackSrv.lock:
            CallbackSrv.calls.append(rec)
            fail = CallbackSrv.fail_times > 0
            if fail:
                CallbackSrv.fail_times -= 1
        if fail:
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


def start_cb_srv():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), CallbackSrv)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d/api/eg/cb" % srv.server_address[1]


def wait_for(fn, timeout=10.0, step=0.05):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


def http(method, url, body=None, timeout=20, headers=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {}), dict(r.headers)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw), dict(e.headers or {})
        except Exception:
            return e.code, {"_raw": raw[:200].decode("utf-8", "replace")}, {}


# ================================================================ A 通用能力
def part_a(tmp, cb_url):
    print("\n--- A 通用能力 (shared/async_push.py) ---")

    check("A1 不带回调字段 -> parse_request 返回 None",
          AP.parse_request({"prompt": "x"}) is None)

    spec = AP.parse_request({"sync_callback_url": cb_url, "task_id": "T0",
                             "sync_callback_token": "tk", "mode": "ASYNC",
                             "max_sync_seconds": "120"})
    check("A2 字段解析 + mode 小写归一 + max_sync_seconds 转 int",
          spec and spec["mode"] == "async" and spec["max_sync_seconds"] == 120
          and spec["url"] == cb_url, spec)

    check("A3 非 http(s) 回调地址被拒",
          (AP.parse_request({"sync_callback_url": "ftp://h/x"}) or {}).get("error"))

    check("A4 allow_private=False 时内网地址被拒",
          (AP.parse_request({"sync_callback_url": "http://127.0.0.1:1/cb"},
                            allow_private=False) or {}).get("error"))

    p0 = {"prompt": "p", "n": 2, "size": "1024x1024", "task_id": "T",
          "sync_callback_url": cb_url, "sync_callback_token": "k",
          "mode": "auto", "max_sync_seconds": 60}
    stripped = AP.strip_fields(p0)
    check("A5 strip_fields 只剥 5 个回调字段",
          stripped == {"prompt": "p", "n": 2, "size": "1024x1024"}, stripped)

    from core.cache import ResponseCache
    check("A6 回调字段不进缓存键 (make_key 白名单)",
          ResponseCache.make_key("image", stripped) == ResponseCache.make_key("image", {"prompt": "p", "n": 2, "size": "1024x1024"}))

    lat = AP.LatencyBook(os.path.join(tmp, "lat-a.json"))
    cfg = AP.load_cfg({})
    check("A7 冷启动估时 = bootstrap_estimate_sec",
          AP.estimate_seconds(lat, "m1", cfg) == float(cfg["bootstrap_estimate_sec"]))
    lat.observe("m1", 10.0)
    lat.observe("m1", 20.0)
    lat.observe("m1", 30.0)
    check("A8 估时 = p50*1.3 (20*1.3=26)",
          abs(AP.estimate_seconds(lat, "m1", cfg) - 26.0) < 0.01,
          AP.estimate_seconds(lat, "m1", cfg))
    lat2 = AP.LatencyBook(os.path.join(tmp, "lat-a.json"))
    check("A9 耗时簿落盘可重载", abs((lat2.p50("m1") or 0) - 20.0) < 0.01)

    s_async = AP.parse_request({"sync_callback_url": cb_url, "mode": "async"})
    s_sync = AP.parse_request({"sync_callback_url": cb_url, "mode": "sync"})
    s_auto = AP.parse_request({"sync_callback_url": cb_url})
    check("A10 mode=async 直接异步", AP.decide(s_async, lat, "m1", cfg)[0] == "async")
    check("A11 mode=sync 直接同步", AP.decide(s_sync, lat, "m1", cfg)[0] == "sync")
    lat.observe("slow", 200.0)
    check("A12 auto + 估时超预算 -> 异步", AP.decide(s_auto, lat, "slow", cfg)[0] == "async")
    check("A13 auto + 估时小于预算 -> 同步", AP.decide(s_auto, lat, "m1", cfg)[0] == "sync")
    cap_spec = AP.parse_request({"sync_callback_url": cb_url, "max_sync_seconds": 9999})
    check("A14 max_sync_seconds 被 sync_budget_cap_sec 夹住",
          AP.sync_budget(cap_spec, cfg) == float(cfg["sync_budget_cap_sec"]),
          AP.sync_budget(cap_spec, cfg))

    # ---- 任务存储
    store = AP.TaskStore(os.path.join(tmp, "tasks-a"), ttl_hours=0.0001)
    rec = store.create("T-A", kind="image", model="m1", eta_seconds=26,
                       callback={"url": cb_url, "token": "tk"}, result=None)
    check("A15 create/get 往返", (store.get("T-A") or {}).get("task_id") == "T-A")
    store.update("T-A", status="succeeded")
    check("A16 update 落盘", (store.get("T-A") or {}).get("status") == "succeeded")
    check("A17 原子写无 .tmp 残留",
          not [n for n in os.listdir(store.dir) if n.endswith(".tmp")],
          os.listdir(store.dir))
    check("A18 list 能列出", len(store.list()) == 1)
    old = time.time() - 3600
    for n in os.listdir(store.dir):
        os.utime(os.path.join(store.dir, n), (old, old))
    n_purged = store.purge()
    check("A19 TTL 清理终态记录", n_purged == 1 and not store.list(), n_purged)

    # ---- 回调 body
    img = os.path.join(tmp, "x.png")
    with open(img, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + b"a" * 200)
    body1 = AP.build_callback_body({"task_id": "T-B", "kind": "image", "status": "succeeded",
                                    "model": "m1", "created_at": 1, "finished_at": 2,
                                    "result": {"paths": [img], "saved": [], "size": "1024x1024",
                                               "cost_sec": 12.5, "gateway": {"via": "g::m1"}}},
                                   {"max_inline_bytes": 0})
    raw = open(img, "rb").read()
    check("A20 单图内嵌 base64 + image_b64 + sha256 正确",
          body1["images"][0]["b64"] == base64.b64encode(raw).decode()
          and body1.get("image_b64") == body1["images"][0]["b64"]
          and body1["images"][0]["sha256"] == hashlib.sha256(raw).hexdigest()
          and body1["inline"] is True, body1.get("total_bytes"))
    body2 = AP.build_callback_body({"task_id": "T-B", "kind": "image", "status": "succeeded",
                                    "result": {"paths": [img], "saved": []}},
                                   {"max_inline_bytes": 10})
    check("A21 超过 max_inline_bytes 时去掉 b64 并标 inline=false",
          body2["inline"] is False and "b64" not in body2["images"][0]
          and "image_b64" not in body2)

    # ---- 推送: 重试 / 放弃 / 幂等
    CallbackSrv.calls.clear()
    CallbackSrv.fail_times = 2
    store2 = AP.TaskStore(os.path.join(tmp, "tasks-b"), ttl_hours=24)
    pcfg = dict(cfg)
    pcfg["retry_seconds"] = [0.2, 0.2, 0.2]
    pcfg["push_timeout_sec"] = 5
    pusher = AP.Pusher(store2, pcfg, log=None)
    store2.create("T-R", kind="image", model="m1",
                  callback={"url": cb_url, "token": "tk"},
                  result={"paths": [img], "saved": [], "size": "1x1", "cost_sec": 1})
    store2.update("T-R", status="succeeded", finished_at=int(time.time()))
    pusher.submit("T-R")
    ok = wait_for(lambda: (store2.get("T-R") or {}).get("push", {}).get("state") == "pushed", 10)
    check("A22 500 后按退避重试, 最终 pushed", bool(ok),
          (store2.get("T-R") or {}).get("push"))
    check("A23 重试次数 = 1 次初始 + 2 次重试", len(CallbackSrv.calls) == 3,
          len(CallbackSrv.calls))
    check("A24 回调带 Bearer token + X-EG-Task-Id",
          hget(CallbackSrv.calls[0]["headers"], "Authorization") == "Bearer tk"
          and hget(CallbackSrv.calls[0]["headers"], "X-EG-Task-Id") == "T-R",
          hget(CallbackSrv.calls[0]["headers"], "Authorization"))
    n_before = len(CallbackSrv.calls)
    pusher.submit("T-R")
    time.sleep(1.0)
    check("A25 pushed 之后再次 submit 不重推", len(CallbackSrv.calls) == n_before,
          len(CallbackSrv.calls) - n_before)

    CallbackSrv.calls.clear()
    CallbackSrv.fail_times = 99
    store3 = AP.TaskStore(os.path.join(tmp, "tasks-c"), ttl_hours=24)
    pusher3 = AP.Pusher(store3, pcfg, log=None)
    store3.create("T-G", kind="image", callback={"url": cb_url, "token": None},
                  result={"paths": [img], "saved": []})
    store3.update("T-G", status="failed", finished_at=int(time.time()), error="boom")
    pusher3.submit("T-G")
    ok = wait_for(lambda: (store3.get("T-G") or {}).get("push", {}).get("state") == "gave_up", 12)
    check("A26 全失败后 gave_up (共试 4 次)",
          bool(ok) and len(CallbackSrv.calls) == 4, len(CallbackSrv.calls))
    check("A27 失败回调也带 error 字段",
          (CallbackSrv.calls[0]["body"] or {}).get("error") == "boom")
    CallbackSrv.fail_times = 0

    # ---- 重启补推
    CallbackSrv.calls.clear()
    store4 = AP.TaskStore(os.path.join(tmp, "tasks-d"), ttl_hours=24)
    pusher4 = AP.Pusher(store4, pcfg, log=None)
    store4.create("T-P", kind="image", callback={"url": cb_url, "token": None},
                  result={"paths": [img], "saved": []})
    store4.update("T-P", status="succeeded", finished_at=int(time.time()))
    n = AP.resume_pending(store4, pusher4, None)
    ok = wait_for(lambda: (store4.get("T-P") or {}).get("push", {}).get("state") == "pushed", 10)
    check("A28 resume_pending 补推未完成记录", n == 1 and bool(ok), n)


# ================================================================ B 图片网关
def part_b(tmp, cb_url):
    print("\n--- B 图片网关路由 (2026-11-25) ---")
    m = load_mod("imggw", os.path.join("image", "image-gateway.py"))
    m.LOG = logging.getLogger("selftest-img")
    m.LOG.addHandler(logging.NullHandler())

    img_dir = os.path.join(tmp, "b-images")
    os.makedirs(img_dir, exist_ok=True)
    m.CFG = {
        "default_model": "fake-img",
        "output_dir": img_dir,
        "groups": [],
        "async_callback": {"enabled": True, "sync_budget_sec": 45,
                           "retry_seconds": [0.2, 0.2], "push_timeout_sec": 5,
                           "poll_ttl_hours": 24, "max_inline_bytes": 0},
    }
    m._EG_ROOT = tmp              # async 状态落在临时目录
    m._ASYNC = None

    calls = []

    def fake_handle(payload):
        calls.append(dict(payload))
        time.sleep(0.5)
        fn = "fake-%d.png" % len(calls)
        fp = os.path.join(img_dir, fn)
        with open(fp, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"B" * 128)
        return 200, {
            "created": int(time.time()),
            "data": [{"url": "http://x/files/" + fn}],
            "saved": [{"ok": True, "file": fn, "local_path": fp,
                       "local_url": "http://x/files/" + fn}],
            "_gateway": {"via": "g::fake-img", "group": "g", "model": "fake-img",
                         "cost_sec": 0.5, "attempts": 1},
        }, "g::fake-img"

    m.handle_image = fake_handle
    m.EG_ROUTE = type("R", (), {"report_via": staticmethod(lambda mk: None)})()

    class FakePipe:
        def run(self, ctx, invoke):
            st, body = invoke(ctx.model, ctx.payload)
            ctx.status, ctx.body = st, body

    m.get_pipeline = lambda *a, **k: FakePipe()

    srv = m.RobustServer(("127.0.0.1", 0), m.Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % port
    CallbackSrv.calls.clear()
    CallbackSrv.fail_times = 0
    try:
        # B1 老调用方: 不带任何新字段
        st, body, _ = http("POST", base + "/v1/images/generations",
                           {"model": "fake-img", "prompt": "b1", "n": 1, "size": "1024x1024"})
        check("B1 不带回调字段 -> 200 且响应结构不变",
              st == 200 and body.get("data") and body.get("saved") and "task_id" not in body,
              st)
        check("B2 同步路径不写异步任务库", len(m._async_rt()["store"].list()) == 0)
        check("B3 同步路径已学耗时样本",
              m._async_rt()["latency"].samples("fake-img") >= 1)

        # B2 async: 立刻 202, 之后回调
        t0 = time.time()
        st, body, _ = http("POST", base + "/v1/images/generations",
                           {"model": "fake-img", "prompt": "b2", "n": 1,
                            "task_id": "T-1", "mode": "async",
                            "sync_callback_url": cb_url,
                            "sync_callback_token": "tk-1"})
        dt = time.time() - t0
        check("B4 mode=async -> 202 且立刻返回 (<1.5s)", st == 202 and dt < 1.5, (st, round(dt, 2)))
        check("B5 202 body 含 task_id / poll_url / eta_seconds",
              body.get("task_id") == "T-1" and body.get("poll_url") == "/v1/tasks/T-1"
              and body.get("eta_seconds") is not None, body)

        got = wait_for(lambda: [c for c in CallbackSrv.calls
                                if c["body"].get("task_id") == "T-1"], 15)
        check("B6 出图完成后收到回调", bool(got))
        cb = (got or [{}])[0]
        cb_body = cb.get("body") or {}
        fn = os.path.join(img_dir, "fake-2.png")
        raw = open(fn, "rb").read() if os.path.isfile(fn) else b""
        check("B7 回调 status=succeeded 且内嵌 base64 与落盘字节一致",
              cb_body.get("status") == "succeeded"
              and (cb_body.get("image_b64") or "") == base64.b64encode(raw).decode()
              and (cb_body.get("images") or [{}])[0].get("sha256") == hashlib.sha256(raw).hexdigest(),
              cb_body.get("status"))
        check("B8 回调带 Bearer token 与 task 头",
              hget(cb.get("headers"), "Authorization") == "Bearer tk-1"
              and hget(cb.get("headers"), "X-EG-Task-Id") == "T-1",
              hget(cb.get("headers"), "Authorization"))
        rec = m._async_rt()["store"].get("T-1") or {}
        check("B9 任务记录 push.state=pushed",
              (rec.get("push") or {}).get("state") == "pushed", rec.get("push"))
        n0 = len(CallbackSrv.calls)
        time.sleep(1.2)
        check("B10 同一 task 只推一次", len(CallbackSrv.calls) == n0,
              len(CallbackSrv.calls) - n0)

        # B3 幂等重放
        n_img = len(calls)
        st, body, _ = http("POST", base + "/v1/images/generations",
                           {"model": "fake-img", "prompt": "b2", "n": 1,
                            "task_id": "T-1", "mode": "async",
                            "sync_callback_url": cb_url,
                            "sync_callback_token": "tk-1"})
        check("B11 同 task_id 幂等重放 -> 200 直接给结果", st == 200 and body.get("result"), st)
        check("B12 幂等重放不重新出图", len(calls) == n_img, (len(calls), n_img))
        time.sleep(1.0)
        check("B13 幂等重放不再次回调", len(CallbackSrv.calls) == n0)

        # B4 冲突
        st, body, _ = http("POST", base + "/v1/images/generations",
                           {"model": "fake-img", "prompt": "DIFFERENT", "n": 1,
                            "task_id": "T-1", "mode": "async",
                            "sync_callback_url": cb_url})
        check("B14 同 task_id 但参数不同 -> 409", st == 409, st)

        # B5 兜底拉取
        st, body, _ = http("GET", base + "/v1/tasks/T-1")
        check("B15 GET /v1/tasks/<id> 返回同一份结果",
              st == 200 and (body.get("result") or {}).get("images"), st)
        st, _, _ = http("GET", base + "/v1/tasks/nope")
        check("B16 GET 未知 task -> 404", st == 404, st)

        # B6 回调字段不透传给 handle_image
        leaked = [k for k in ("task_id", "sync_callback_url", "sync_callback_token",
                              "mode", "max_sync_seconds")
                  if any(k in c for c in calls)]
        check("B17 回调字段不进 handle_image payload", not leaked, leaked)

        # B7 带回调但 mode=sync: 走同步, 不回调
        n0 = len(CallbackSrv.calls)
        st, body, _ = http("POST", base + "/v1/images/generations",
                           {"model": "fake-img", "prompt": "b-sync", "n": 1,
                            "task_id": "T-S", "mode": "sync",
                            "sync_callback_url": cb_url})
        time.sleep(1.0)
        check("B18 mode=sync 即使带回调也同步 200 且不推送",
              st == 200 and len(CallbackSrv.calls) == n0, (st, len(CallbackSrv.calls) - n0))

        # B8 回调地址非法 -> 400
        st, body, _ = http("POST", base + "/v1/images/generations",
                           {"model": "fake-img", "prompt": "b-bad",
                            "sync_callback_url": "ftp://h/cb"})
        check("B19 非法回调地址 -> 400", st == 400 and "error" in body, st)

        # B9 管理接口
        st, body, _ = http("GET", base + "/admin/async-tasks")
        check("B20 /admin/async-tasks 有记录且不含 base64/token",
              st == 200 and body.get("count", 0) >= 1
              and "callback" not in json.dumps(body) and "b64" not in json.dumps(body),
              body.get("count"))
    finally:
        srv.shutdown()


# ================================================================ C 视频出口
def part_c(tmp, cb_url):
    print("\n--- C 视频网关出口 (默认关闭) ---")
    v = load_mod("vidgw", os.path.join("video", "video-gateway.py"))
    v.LOG = logging.getLogger("selftest-vid")
    v.LOG.addHandler(logging.NullHandler())
    v.CFG = {"async_callback": {"enabled": False, "retry_seconds": [0.2],
                                "push_timeout_sec": 5, "poll_ttl_hours": 24},
             "output_dir": tmp, "groups": [], "port": 8799}
    v._EG_ROOT = tmp
    v._ASYNC = None
    CallbackSrv.calls.clear()

    mp4 = os.path.join(tmp, "fake.mp4")
    raw = b"\x00\x00\x00\x18ftypmp42" + b"V" * 500
    with open(mp4, "wb") as f:
        f.write(raw)
    task = {"id": "vt_abc", "status": "completed", "model": "v-model",
            "local_path": mp4, "file": "fake.mp4", "group": "g",
            "callback": {"url": cb_url, "token": "vtk"},
            "client_task_id": "VC-1"}

    v._async_video_hook(dict(task))
    time.sleep(0.8)
    check("C1 默认 enabled=false: 不落库", len(v._async_rt()["store"].list()) == 0,
          len(v._async_rt()["store"].list()))
    check("C2 默认关闭时不推送", len(CallbackSrv.calls) == 0, len(CallbackSrv.calls))

    v.CFG["async_callback"]["enabled"] = True
    v._ASYNC = None
    v._async_video_hook(dict(task))
    got = wait_for(lambda: [c for c in CallbackSrv.calls
                            if c["body"].get("task_id") == "VC-1"], 15)
    check("C3 开启后按调用方 task_id 推送", bool(got))
    b = ((got or [{}])[0].get("body") or {})
    check("C4 视频默认只推元数据(不内嵌 base64)",
          (b.get("video") or {}).get("bytes") == len(raw)
          and (b.get("video") or {}).get("sha256") == hashlib.sha256(raw).hexdigest()
          and "b64" not in (b.get("video") or {}) and b.get("inline") is False, b.get("video"))
    check("C5 视频回调带 token",
          hget((got or [{}])[0].get("headers"), "Authorization") == "Bearer vtk")
    n0 = len(CallbackSrv.calls)
    v._async_video_hook(dict(task))       # 重复终态
    time.sleep(1.0)
    check("C6 重复终态不重推", len(CallbackSrv.calls) == n0, len(CallbackSrv.calls) - n0)
    return v


def part_d(v):
    """视频上游报失败时必须立刻落 failed —— 改造前会被轮询线程吞掉，等到超时。"""
    print("\n--- D 视频轮询失败落地 ---")
    hooked = []
    v._async_video_hook = lambda t: hooked.append((t or {}).get("id"))

    def mk(tid, status="processing"):
        with v.TASKS_LOCK:
            v.TASKS[tid] = {"id": tid, "status": status, "created_at": int(time.time()),
                            "group": "g", "upstream_task_id": "u1", "model": "m"}

    mk("t1")
    v._poll_once = lambda t: (True, "上游任务失败: boom")
    v._poll_apply({"id": "t1"})
    got = v.get_task("t1")
    check("D1 上游失败立刻落 failed", got["status"] == "failed", got["status"])
    check("D2 失败原因写入任务",
          "boom" in (got.get("error") or ""), got.get("error"))
    check("D3 失败触发一次终态出口", hooked == ["t1"], hooked)

    hooked.clear()
    mk("t2")
    v._poll_once = lambda t: (False, None)
    v._poll_apply({"id": "t2"})
    check("D4 仍在跑的任务不动", v.get_task("t2")["status"] == "processing")
    check("D5 未终态不推回调", hooked == [], hooked)

    hooked.clear()
    mk("t3", status="completed")
    v._poll_once = lambda t: (True, "上游任务失败: late")
    v._poll_apply({"id": "t3"})
    check("D6 已收尾的任务不被覆盖", v.get_task("t3")["status"] == "completed")
    check("D7 已收尾不重复推回调", hooked == [], hooked)

    mk("t4")
    v._poll_once = lambda t: (True, None)
    v._poll_apply({"id": "t4"})
    check("D8 成功分支仍由 _finish_video 收尾",
          v.get_task("t4")["status"] == "processing")


def main():
    tmp = tempfile.mkdtemp(prefix="eg-p10-")
    cb_srv, cb_url = start_cb_srv()
    print("临时目录:", tmp)
    print("假回调端:", cb_url)
    try:
        part_a(tmp, cb_url)
        part_b(tmp, cb_url)
        v = part_c(tmp, cb_url)
        part_d(v)
    finally:
        cb_srv.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n== 通过 %d / %d ==" % (len(PASS), len(PASS) + len(FAIL)))
    if FAIL:
        print("失败项:")
        for f in FAIL:
            print("  -", f)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
