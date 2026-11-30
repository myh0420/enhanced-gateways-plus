#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自测: 视频投递三态 + 提交幂等 + 回调 URL (P11)  -- 2026-11-26
=============================================================
完全离线:
  * 不起真实上游: submit_video 被替换成「造一个假任务」
  * 不碰线上 8799: 直接调路由函数, handler 用假的 _send/_wait_task
  * 不落盘: 只测路由层的判定与响应

覆盖:
  D1 不带新字段 -> 202 立即返回（老调用方行为不变）
  D2 delivery=async + wait -> 仍是立即 202，不阻塞
  D3 delivery=sync + 已完成 -> 200 + url
  D4 delivery=sync + 未完成 -> 202 + Location/Retry-After
  D5 delivery=auto + wait 超时 -> 202（不再是 200+processing）
  D6 mode=keyframe 与回调字段共存 -> mode 不被剥掉
  D7 同 task_id 在跑 -> 202 同一任务、不重复提交
  D8 同 task_id 已完成 -> 200 重放 + X-EG-Idempotent-Replay
  D9 同 task_id 不同参数 -> 409
  D10 回调 body 的 video 段带 url / local_url
  D11 mode=async 老写法 -> 映射成投递模式，不污染生成模式

用法: python tools/selftest_p11_video_delivery.py
"""
import importlib.util
import json
import logging
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "shared"), os.path.join(ROOT, "video")):
    if p not in sys.path:
        sys.path.insert(0, p)

PASS, FAIL = [], []


def check(name, cond, detail=None):
    if cond:
        PASS.append(name)
        print("PASS", name)
    else:
        FAIL.append(name)
        print("FAIL", name, "" if detail is None else repr(detail)[:300])


def load_mod(name, rel):
    path = os.path.join(ROOT, rel)
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


class FakeHandler:
    def __init__(self, payload, wait_result=None, resolver=None):
        self._payload = payload
        self._wait_result = wait_result
        self._resolver = resolver
        self.sent = None
        self.waited = None

    def _read_body(self):
        return dict(self._payload)

    def _send(self, code, body, headers=None):
        self.sent = {"code": code, "body": body, "headers": dict(headers or {})}

    def _wait_task(self, tid, wait_sec):
        self.waited = wait_sec
        if self._resolver is not None:
            return self._resolver(tid)
        return self._wait_result


def part_delivery(v):
    print("\n--- D 投递三态 ---")
    calls = []
    state = {"next": "processing"}

    def fake_submit(payload):
        calls.append(dict(payload))
        tid = "vt_%03d" % len(calls)
        t = {"id": tid, "object": "video", "status": "queued", "model": "m",
             "prompt": payload.get("prompt"), "progress": 0,
             "created_at": int(time.time()), "updated_at": int(time.time()),
             "url": None, "local_url": None, "file": None, "local_path": None,
             "error": None}
        if state["next"] == "completed":
            t.update(status="completed", progress=100, url="http://up/v.mp4",
                     file="v.mp4", local_url="http://127.0.0.1:8799/files/v.mp4")
        with v.TASKS_LOCK:
            v.TASKS[tid] = t
        return 202, dict(v.get_task(tid)), v.get_task(tid)

    v.submit_video = fake_submit
    v._eg_video_audit = lambda payload, status, resp, task=None, emit=True: ({}, resp)

    base = {"prompt": "一只猫", "model": "agnes-video-2.5-flash"}

    # D1 老调用方: 什么都不带
    state["next"] = "processing"
    h = FakeHandler(dict(base))
    v._eg_video_submit(h, {"path": "/v1/videos"})
    check("D1 不带新字段 -> 202 立即", h.sent["code"] == 202 and len(calls) == 1,
          h.sent)
    check("D1b 202 带 poll_url/task_url",
          h.sent["body"].get("poll_url") == "/v1/videos/vt_%03d" % len(calls)
          and h.sent["body"].get("task_url"), h.sent["body"])
    check("D1c 未等待", h.waited is None)

    # D2 async 明确不阻塞
    calls.clear()
    payload = dict(base, delivery="async", wait=60)
    h = FakeHandler(payload)
    v._eg_video_submit(h, {"path": "/v1/videos"})
    check("D2 delivery=async 忽略 wait -> 202 立即",
          h.sent["code"] == 202 and h.waited is None, (h.sent["code"], h.waited))
    check("D2b delivery 回显", h.sent["body"].get("delivery") == "async", h.sent["body"])

    # D3 sync + 已完成 -> 200
    calls.clear()
    state["next"] = "completed"
    h = FakeHandler(dict(base, delivery="sync", max_sync_seconds=5),
                    resolver=v.get_task)
    v._eg_video_submit(h, {"path": "/v1/videos"})
    check("D3 sync 完成 -> 200", h.sent["code"] == 200, h.sent)
    check("D3b 200 带 url", h.sent["body"].get("url") == "http://up/v.mp4",
          h.sent["body"].get("url"))
    check("D3c 预算取 max_sync_seconds", h.waited == 5, h.waited)

    # D4 sync + 未完成 -> 202 + Location/Retry-After
    calls.clear()
    state["next"] = "processing"
    h = FakeHandler(dict(base, delivery="sync", max_sync_seconds=2))
    v._eg_video_submit(h, {"path": "/v1/videos"})
    check("D4 sync 超时 -> 202", h.sent["code"] == 202, h.sent["code"])
    check("D4b 带 Location", h.sent["headers"].get("Location", "").startswith("/v1/videos/"),
          h.sent["headers"])
    check("D4c 带 Retry-After", str(h.sent["headers"].get("Retry-After", "")).isdigit(),
          h.sent["headers"])
    check("D4d body 是 processing 而非 completed",
          h.sent["body"].get("status") in ("queued", "processing"), h.sent["body"].get("status"))

    # D5 auto + wait 超时 -> 也是 202（老行为是 200+processing）
    calls.clear()
    h = FakeHandler(dict(base, wait=3))
    v._eg_video_submit(h, {"path": "/v1/videos"})
    check("D5 auto+wait 超时 -> 202", h.sent["code"] == 202, h.sent["code"])
    check("D5b 预算取 wait", h.waited == 3, h.waited)

    # D6 mode=keyframe 不能被剥掉
    calls.clear()
    payload = dict(base, mode="keyframe", image="data:image/png;base64,AAA",
                   task_id="K-1", sync_callback_url="http://127.0.0.1:9999/cb")
    h = FakeHandler(payload)
    v._eg_video_submit(h, {"path": "/v1/videos"})
    sent = calls[-1]
    check("D6 送上游时 mode 仍在", sent.get("mode") == "keyframe", sent.get("mode"))
    check("D6b 控制字段已剥离",
          not any(k in sent for k in ("task_id", "sync_callback_url", "delivery")),
          [k for k in ("task_id", "sync_callback_url", "delivery") if k in sent])

    # D7 同 task_id 在跑 -> 202 同一任务，不再提交
    n0 = len(calls)
    h = FakeHandler(payload)
    v._eg_video_submit(h, {"path": "/v1/videos"})
    check("D7 重放在跑 -> 202", h.sent["code"] == 202, h.sent["code"])
    check("D7b 未重复提交", len(calls) == n0, len(calls) - n0)
    check("D7c 标记幂等重放",
          h.sent["headers"].get("X-EG-Idempotent-Replay") == "1", h.sent["headers"])

    # D8 同 task_id 已完成 -> 200 重放
    tid = v._client_get("K-1")["task_id"]
    v._update_task(tid, status="completed", url="http://up/done.mp4",
                   file="done.mp4", local_url="http://127.0.0.1:8799/files/done.mp4")
    n0 = len(calls)
    h = FakeHandler(payload)
    v._eg_video_submit(h, {"path": "/v1/videos"})
    check("D8 完成态重放 -> 200", h.sent["code"] == 200, h.sent["code"])
    check("D8b 不重复提交", len(calls) == n0)
    check("D8c 返回既有结果", h.sent["body"].get("url") == "http://up/done.mp4",
          h.sent["body"].get("url"))

    # D9 同 task_id 不同参数 -> 409
    h = FakeHandler(dict(payload, prompt="另一只狗"))
    v._eg_video_submit(h, {"path": "/v1/videos"})
    check("D9 参数冲突 -> 409", h.sent["code"] == 409, h.sent["code"])
    check("D9b 409 带 existing_id",
          (h.sent["body"].get("error") or {}).get("existing_id") == tid,
          h.sent["body"])

    # D11 mode=async 老写法
    calls.clear()
    state["next"] = "processing"
    h = FakeHandler(dict(base, mode="async", wait=30))
    v._eg_video_submit(h, {"path": "/v1/videos"})
    check("D11 mode=async 兼容 -> 202 立即", h.sent["code"] == 202 and h.waited is None,
          (h.sent["code"], h.waited))
    check("D11b 不再把 async 当生成模式送上游",
          "mode" not in calls[-1], calls[-1].get("mode"))


def part_callback(v, tmp):
    print("\n--- D10 回调 URL 字段 ---")
    mp4 = os.path.join(tmp, "v.mp4")
    raw = b"\x00\x00\x00\x18ftypmp42" + b"V" * 256
    with open(mp4, "wb") as f:
        f.write(raw)
    seen = []
    v._async_rt = lambda: {"store": FakeStore(seen), "pusher": FakePusher(), "cfg": {}}
    task = {"id": "vt_cb", "status": "completed", "model": "m", "file": "v.mp4",
            "local_path": mp4, "url": "http://up/v.mp4",
            "local_url": "http://127.0.0.1:8799/files/v.mp4",
            "callback": {"url": "http://127.0.0.1:9999/cb", "token": "t"},
            "client_task_id": "CB-1"}
    v._async_video_hook(dict(task))
    vid = (seen[-1] if seen else {}).get("result", {}).get("video") or {}
    check("D10 video.url 存在", vid.get("url") == "http://up/v.mp4", vid)
    check("D10b video.local_url 存在",
          vid.get("local_url") == "http://127.0.0.1:8799/files/v.mp4", vid)
    check("D10c bytes/sha256 已算",
          vid.get("bytes") == len(raw) and len(vid.get("sha256") or "") == 64, vid)


def part_alias(v, tmp):
    """E 段: 按 client task_id 兜底查询 + local_path 绝对路径。"""
    print("\n--- E 兜底查询 / 产物路径 ---")

    class H:
        def __init__(self, path):
            self.ctx = {"path": path}
            self.code = None
            self.body = None

        def _send(self, code, body, headers=None):
            self.code, self.body = code, body

    # E1 在跑的任务：按 client task_id 查要能命中（靠提交时写的索引换算网关 id）
    v.TASKS["vt_run"] = {"id": "vt_run", "status": "processing", "model": "m",
                         "client_task_id": "CID-E1"}
    v._client_remember("CID-E1", "vt_run", "sig-e1")
    h = H("/v1/tasks/CID-E1")
    v._eg_video_task_alias(h, h.ctx)
    check("E1 client_task_id 可查在跑任务",
          h.code == 200 and (h.body or {}).get("status") == "processing", h.code)
    check("E1b 回显 client task_id", (h.body or {}).get("task_id") == "CID-E1", h.body)

    # E2 网关内部 id 直接查也通
    h2 = H("/v1/tasks/vt_run")
    v._eg_video_task_alias(h2, h2.ctx)
    check("E2 网关 id 直接可查", h2.code == 200 and (h2.body or {}).get("status") == "processing", h2.code)

    # E3 完全不认识 → 404
    h3 = H("/v1/tasks/nope-e3")
    v._eg_video_task_alias(h3, h3.ctx)
    check("E3 未知 id 返 404", h3.code == 404, h3.code)

    # E4 落盘路径必须是绝对路径（调用方在同机直接 open）
    real_dl = v.gw_core.download_to_file

    def fake_dl(url, dest, timeout=0, log=None):
        with open(dest, "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42" + b"V" * 64)
        return True, 72

    v.gw_core.download_to_file = fake_dl
    v._async_video_hook = lambda t: None
    try:
        v.TASKS["vt_dl"] = {"id": "vt_dl", "status": "processing", "model": "m",
                            "abbr": "", "group": "g"}
        v._finish_video(dict(v.TASKS["vt_dl"]), "http://up/x.mp4")
        lp = (v.get_task("vt_dl") or {}).get("local_path") or ""
        check("E4 local_path 是绝对路径", os.path.isabs(lp), lp)
        check("E4b 文件真的落盘", os.path.isfile(lp), lp)
    finally:
        v.gw_core.download_to_file = real_dl


class FakeStore:
    def __init__(self, seen):
        self.seen = seen

    def get(self, tid):
        return None

    def create(self, tid, **kw):
        self._cur = {"task_id": tid, **kw}

    def update(self, tid, **kw):
        rec = dict(getattr(self, "_cur", {"task_id": tid}))
        rec.update(kw)
        self.seen.append(rec)


class FakePusher:
    def submit(self, tid):
        pass


def main():
    tmp = tempfile.mkdtemp(prefix="eg-p11-")
    v = load_mod("vidgw11", os.path.join("video", "video-gateway.py"))
    v.LOG = logging.getLogger("selftest-p11")
    v.LOG.addHandler(logging.NullHandler())
    v.CFG = {"port": 8799, "host": "127.0.0.1", "groups": [],
             "output_dir": tmp, "poll_interval_sec": 15,
             "sync_budget_sec": 45, "sync_budget_cap_sec": 300,
             "idempotency_ttl_hours": 24, "delivery_default": "auto",
             "async_callback": {"enabled": True, "retry_seconds": [0.2],
                                "push_timeout_sec": 5, "poll_ttl_hours": 24,
                                "max_inline_bytes": 0, "inline_video": False,
                                "allow_private_callback": True}}
    v._EG_ROOT = tmp
    v._ASYNC = None
    print("临时目录:", tmp)
    try:
        part_delivery(v)
        part_callback(v, tmp)
        part_alias(v, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n== 通过 %d / %d ==" % (len(PASS), len(PASS) + len(FAIL)))
    for f in FAIL:
        print("  -", f)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
