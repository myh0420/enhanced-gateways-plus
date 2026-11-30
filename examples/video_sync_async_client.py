#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
视频网关「同步 + 异步」最简客户端示例  -- 2026-11-26
====================================================
这份脚本只依赖标准库，可以直接给调用方当参考实现：
  * 起一个本地回调端点（按 task_id 幂等，收到就立刻 2xx）
  * POST /v1/videos，带 task_id + delivery + max_sync_seconds + 回调地址
  * 200 -> 同步拿到结果；202 -> 等回调，同时用 GET /v1/tasks 兜底轮询

用法:
    python examples/video_sync_async_client.py                 # 只打印将发送的请求（默认，不花钱）
    python examples/video_sync_async_client.py --run           # 真的提交（会消耗上游额度）
    python examples/video_sync_async_client.py --run --delivery async --sync-seconds 0

参数:
    --base           网关地址，默认 http://127.0.0.1:8799
    --model          模型名，默认 agnes-video-2.5-flash
    --prompt         提示词
    --seconds        视频时长（字符串），默认 "5"
    --delivery       auto / sync / async，默认 sync
    --sync-seconds   同步预算，默认 120；0 表示不等待
    --post-timeout   提交请求的 HTTP 超时，默认 300（网关提交阶段可能因上游排队耗时）
    --task-id        幂等键，默认按提示词哈希生成
    --timeout        等回调/轮询的上限秒数，默认 900
    --run            不加就只打印请求
"""
import argparse
import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DONE = threading.Event()
CALLBACKS = []
LOCK = threading.Lock()


class CallbackHandler(BaseHTTPRequestHandler):
    """回调端点要点: 校验 token -> 按 task_id 幂等 -> 立刻 200。"""

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        token = (self.headers.get("Authorization") or "").replace("Bearer ", "")
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            body = {}
        tid = body.get("task_id")
        with LOCK:
            hit = [c for c in CALLBACKS if c.get("task_id") == tid]
            if hit:
                # 幂等: 同一 task_id 重复推送只记一次，但仍然返 200（否则网关会一直重试）
                print("[cb] 重复推送 task_id=%s attempt=%s（忽略）"
                      % (tid, body.get("attempt")))
            else:
                CALLBACKS.append(body)
                v = body.get("video") or {}
                print("[cb] status=%s task_id=%s bytes=%s local_url=%s token=%s"
                      % (body.get("status"), tid, v.get("bytes"),
                         v.get("local_url"), "ok" if token else "缺失"))
        if body.get("status") in ("succeeded", "failed") and not hit:
            DONE.set()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *a):
        pass


def post_json(url, payload, timeout=300):
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}"), dict(r.headers)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "ignore")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"raw": raw[:500]}
        return e.code, body, dict(e.headers or {})


def get_json(url, timeout=30):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        return e.code, {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8799")
    ap.add_argument("--model", default="agnes-video-2.5-flash")
    ap.add_argument("--prompt", default="雨夜的老巷，油纸伞下的人回头，电影感")
    ap.add_argument("--seconds", default="5")
    ap.add_argument("--delivery", default="sync", choices=["auto", "sync", "async"])
    ap.add_argument("--sync-seconds", type=int, default=120)
    ap.add_argument("--task-id", default=None)
    ap.add_argument("--post-timeout", type=int, default=300)
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--run", action="store_true")
    a = ap.parse_args()

    # 1) 本地回调端点（随机端口，避免和 8765 抢）
    srv = ThreadingHTTPServer(("127.0.0.1", 0), CallbackHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    cb_url = "http://127.0.0.1:%d/eg/video-callback" % srv.server_address[1]

    task_id = a.task_id or ("demo-" + hashlib.sha1(
        a.prompt.encode("utf-8")).hexdigest()[:10])
    payload = {
        "prompt": a.prompt,
        "model": a.model,
        "seconds": a.seconds,
        "task_id": task_id,
        "delivery": a.delivery,
        "sync_callback_url": cb_url,
        "sync_callback_token": "demo-token",
    }
    if a.sync_seconds > 0:
        payload["max_sync_seconds"] = a.sync_seconds

    print("回调端点:", cb_url)
    print("请求体:")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    if not a.run:
        print("\n[dry-run] 加 --run 才会真的提交")
        srv.shutdown()
        return 0

    # 2) 提交：HTTP 超时要比同步预算宽，也要盖住网关的"提交阶段"——
    #    delivery=async 只是不等出片，提交本身仍可能被上游排队卡住（网关内部重试）。
    t0 = time.time()
    code, body, _ = post_json(a.base + "/v1/videos", payload,
                              timeout=max(a.post_timeout, a.sync_seconds + 30))
    print("\nPOST -> HTTP %s  (%.1fs)  status=%s"
          % (code, time.time() - t0, body.get("status")))
    if code not in (200, 202):
        print(json.dumps(body, ensure_ascii=False, indent=2)[:1500])
        srv.shutdown()
        return 1

    # 3) 同步命中：直接就是最终结果
    if body.get("status") == "completed":
        print("同步拿到结果:", body.get("local_path") or body.get("local_url"))
        srv.shutdown()
        return 0
    if body.get("status") == "failed":
        print("同步返回失败:", body.get("error"))
        srv.shutdown()
        return 1

    # 4) 没完成：等回调，同时用 /v1/tasks 兜底轮询
    print("任务已受理: id=%s poll_url=%s" % (body.get("id"), body.get("poll_url")))
    deadline = time.time() + a.timeout
    while time.time() < deadline:
        if DONE.wait(timeout=5):
            break
        code, t = get_json("%s/v1/tasks/%s" % (a.base, task_id))
        st = (t or {}).get("status")
        if st in ("succeeded", "failed"):
            print("[poll] 兜底查到终态: %s" % st)
            DONE.set()
            break
        print("[poll] status=%s push=%s" % (st, (t or {}).get("push")))

    srv.shutdown()
    print("\n回调次数: %d" % len(CALLBACKS))
    if CALLBACKS:
        print(json.dumps(CALLBACKS[0], ensure_ascii=False, indent=2)[:2000])
        return 0 if CALLBACKS[0].get("status") == "succeeded" else 1
    print("超时未收到回调（可用 GET /v1/tasks/%s 继续查）" % task_id)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
