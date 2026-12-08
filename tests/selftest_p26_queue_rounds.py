#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自测: 队满重试按"轮"跨组轮转, 不在单个组里死磕 (P26)  -- 2026-12-08
=====================================================================
完全离线:
  * 不起上游: gw_core.http_post_json 被替换成"永远 503 队满"
  * 不真睡: 模块里的 time 换成"睡眠即推进时钟"的假对象
  * 不碰线上 8799 / enh_state

覆盖:
  R1 一轮里先把这个组的 key 全试完, 再换下一个组
  R2 切组才等(30s 起), 组内几把 key 连着试完不等待
  R3 退避 30 -> 60 -> 120
  R4 预算用完前收手, 不越界
  R5 最终仍是 503 upstream_queue_full(语义不变)
  R6 队满冷却中的 key 在后续轮里可以再试(否则第二轮一个都发不出去)
"""
import importlib.util
import os
import sys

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
        print("FAIL", name, "" if detail is None else repr(detail)[:400])


def load_mod(name, rel):
    path = os.path.join(ROOT, rel)
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


class FakeTime:
    def __init__(self):
        self.t = 1000.0
        self.sleeps = []

    def time(self):
        return self.t

    def monotonic(self):
        return self.t

    def sleep(self, sec):
        self.sleeps.append(sec)
        self.t += sec

    def strftime(self, fmt, *a):
        return "fake"


def make_group(name):
    return {
        "name": name,
        "base_url": "http://%s/v1" % name,
        "endpoint": "/videos",
        "credentials": [{"id": "k0", "value": "sk-%s-a" % name},
                        {"id": "k1", "value": "sk-%s-b" % name}],
        "members": [{"model": "agnes-video-2.5-flash", "capabilities": ["video"],
                     "seconds": {"min": 4, "max": 12}, "max_seconds": 12,
                     "resolutions": ["720P"], "aspect_ratios": ["16:9"],
                     "max_pixels": 2073600}],
        "accept_capabilities": ["video"],
    }


def main():
    v = load_mod("video_gateway_p26", "video/video-gateway.py")

    v.CFG = {
        "default_model": "agnes-video-2.5-flash",
        "submit_timeout_sec": 10,
        "task_max_wait_sec": 900,
        "queue_full_retry": 3,
        "queue_full_wait_sec": 30,
        "queue_full_budget_sec": 240,
        "cooldown_seconds": {"queue_full": 120, "server_error": 30},
        "groups": [make_group("g1"), make_group("g2")],
    }
    v.ACT = None
    v.KEY_STATS = None

    posts = []

    def fake_post(url, headers, payload, timeout=None):
        posts.append(url)
        return 503, '{"code":"video_queue_full","message":"full"}', {}

    v.gw_core.http_post_json = fake_post
    ft = FakeTime()
    v.time = ft

    payload = {"model": "agnes-video-2.5-flash", "prompt": "x", "seconds": 5,
               "size": "720P", "aspect_ratio": "16:9", "wait": 1}
    st, body, task = v.submit_video(payload)

    # 期望: g1k0,g1k1,g2k0,g2k1 睡眠 30 / 60 / 120
    seq = [u.split("//")[1].split("/")[0] for u in posts]
    expect = ["g1", "g1", "g2", "g2"] * 2
    check("R1/R2 一轮按组轮转(%d 次 POST)" % len(posts), seq == expect,
          "got=%s" % seq)
    check("R3 退避 30/60/120", ft.sleeps == [30, 60, 120], ft.sleeps)
    check("R4 总等待不超预算", sum(ft.sleeps) <= 240, ft.sleeps)
    check("R5 仍是 503 queue_full", st == 503 and body["error"]["type"] == "upstream_queue_full",
          (st, body.get("error", {}).get("type")))
    check("R6 队满冷却的 key 后续轮仍被重试(切组等待压住轮次)", len(posts) == 8, len(posts))

    # 对照组: 单个组时, 一轮仍把两个 key 都试完
    v2 = load_mod("video_gateway_p26b", "video/video-gateway.py")
    v2.CFG = dict(v.CFG, groups=[make_group("g1")])
    v2.ACT = None
    v2.KEY_STATS = None
    posts2 = []

    def fake_post2(url, headers, payload, timeout=None):
        posts2.append(url)
        return 503, '{"code":"video_queue_full"}', {}

    v2.gw_core.http_post_json = fake_post2
    ft2 = FakeTime()
    v2.time = ft2
    v2.submit_video(payload)
    check("R7 单组时一轮内轮换两把 key", len(posts2) == 8, len(posts2))

    # 组级轮数上限: 国内站免费账号有分钟级速率限制, 只让它参与前 2 轮
    v3 = load_mod("video_gateway_p26c", "video/video-gateway.py")
    g1 = make_group("g1")
    g2 = make_group("g2")
    g2["queue_full_max_rounds"] = 2
    v3.CFG = dict(v.CFG, groups=[g1, g2], queue_full_budget_sec=99999)
    v3.ACT = None
    v3.KEY_STATS = None
    posts3 = []

    def fake_post3(url, headers, payload, timeout=None):
        posts3.append(url)
        return 503, '{"code":"video_queue_full"}', {}

    v3.gw_core.http_post_json = fake_post3
    ft3 = FakeTime()
    v3.time = ft3
    v3.submit_video(payload)
    seq3 = [u.split("//")[1].split("/")[0] for u in posts3]
    check("R8 组级轮数上限只在前 2 轮出现",
          seq3 == ["g1", "g1", "g2", "g2",
                   "g1", "g1", "g2", "g2",
                   "g1", "g1", "g1", "g1"], seq3)

    # 全部 key 都在队满冷却里: 应该等冷却到期后真发一次, 而不是一把都不发就回 503
    v4 = load_mod("video_gateway_p26d", "video/video-gateway.py")
    v4.CFG = dict(v.CFG, groups=[make_group("g1")], queue_full_budget_sec=300)
    v4.ACT = None
    v4.KEY_STATS = None
    posts4 = []

    def fake_post4(url, headers, payload, timeout=None):
        posts4.append(url)
        return 503, '{"code":"video_queue_full"}', {}

    v4.gw_core.http_post_json = fake_post4
    ft4 = FakeTime()
    v4.time = ft4
    for _k in ("k0", "k1"):
        v4.CD.set(v4.gw_core.member_key("g1", "agnes-video-2.5-flash", _k),
                  60, "queue full 503")
    st4, body4, _t4 = v4.submit_video(payload)
    check("R9 全冷却时先等冷却到期再试(不是一把都不发)",
          len(posts4) >= 2 and ft4.sleeps[:1] == [62], (len(posts4), ft4.sleeps[:3]))

    # 预算重试轮成功时的收尾: 不能提交成功就把活动关掉 (用户看到"重试成功了没下文")
    class FakeACT(object):
        def __init__(self):
            self.steps, self.finishes, self.relabels, self.started = [], [], [], []

        def start(self, kind, title, **kw):
            self.started.append(title)
            return "act1"

        def step(self, aid, text, status=None):
            self.steps.append(text)

        def relabel(self, aid, text):
            self.relabels.append(text)

        def finish(self, aid, status, **kw):
            self.finishes.append(status)

        def finish_with_keys(self, aid, status, **kw):
            self.finishes.append(status)

    v5 = load_mod("video_gateway_p26e", "video/video-gateway.py")
    v5.CFG = dict(v.CFG, groups=[make_group("g1")], queue_full_budget_sec=400,
                  _retry={"enabled": True, "budget_sec": 400,
                          "max_retries": 2, "interval": 15})
    v5.ACT = FakeACT()
    v5.KEY_STATS = None

    # 冷却对象换成假的: 这里的 time 是假的, 真 CD 用真实时钟算 remaining(),
    # 假睡的 122 秒推进不动它, 二阶段会一直以为 key 还在冷却。
    class FakeCD(object):
        reason = {}

        def available(self, mk):
            return True

        def remaining(self, mk):
            return 0.0

        def set(self, mk, sec, why=""):
            return None

    v5.CD = FakeCD()
    calls5 = []

    def fake_post5(url, headers, payload, timeout=None):
        calls5.append(url)
        if len(calls5) <= 8:
            return 503, '{"code":"video_queue_full"}', {}
        return 200, '{"video_id":"task_abc","status":"queued"}', {}

    v5.gw_core.http_post_json = fake_post5
    ft5 = FakeTime()
    v5.time = ft5
    st5, body5, t5 = v5.submit_video(payload)
    check("R10 预算重试轮成功返回自家 202 任务",
          st5 == 202 and str(body5.get("id", "")).startswith("vt_"),
          (st5, body5.get("id")))
    check("R10 提交成功不立刻关活动(留给轮询/下载收尾)",
          v5.ACT.finishes == [], v5.ACT.finishes)
    check("R10 任务挂上活动并记下上游 id",
          t5.get("_activity_id") == "act1" and t5.get("upstream_task_id") == "task_abc",
          (t5.get("_activity_id"), t5.get("upstream_task_id")))

    # 停机补偿: 关机的时长不算进任务等待上限, 否则停十几分钟再启动就全判超时
    class FakeEx(object):
        def __init__(self):
            self.jobs = []

        def submit(self, fn):
            self.jobs.append(fn)      # 不真跑, 只看判定

    v6 = load_mod("video_gateway_p26f", "video/video-gateway.py")
    v6.CFG = dict(v.CFG, task_max_wait_sec=900)
    v6.ACT = None
    v6.KEY_STATS = None
    now = 100000
    v6.TASKS.clear()
    v6.TASKS["vt_a"] = {"id": "vt_a", "status": "processing", "created_at": now - 1000,
                        "_paused_sec": 900, "updated_at": now - 1000}
    v6.TASKS["vt_b"] = {"id": "vt_b", "status": "processing", "created_at": now - 1000,
                        "updated_at": now - 1000}
    ex6 = FakeEx()
    v6._poll_tick(ex6, set(), __import__("threading").Lock(), now)
    check("R11 停机时长从任务超时里扣除",
          v6.TASKS["vt_a"].get("status") == "processing", v6.TASKS["vt_a"].get("status"))
    check("R11 没有停机补偿的照旧判超时",
          v6.TASKS["vt_b"].get("status") == "failed", v6.TASKS["vt_b"].get("status"))

    # 平滑停机: 等在飞任务清空后立刻返回
    v6._INFLIGHT.clear()
    v6._INFLIGHT.add("vt_a")
    import threading as _th
    _timer = _th.Timer(0.4, lambda: v6._INFLIGHT.discard("vt_a"))
    _timer.start()
    _t0 = __import__("time").time()
    _ok = v6._drain_wait(5)
    _cost = __import__("time").time() - _t0
    check("R12 平滑停机等在飞任务完成再退出", _ok and _cost < 3, (_ok, round(_cost, 2)))
    v6._INFLIGHT.clear()
    check("R12b 无在飞任务时立即返回", v6._drain_wait(5) is True)

    # 下载原子性: 失败不留半截文件
    import tempfile
    _dir = tempfile.mkdtemp(prefix="egdl_")
    _dest = os.path.join(_dir, "x.mp4")
    _ok2, _info2 = v6.gw_core.download_to_file("http://127.0.0.1:1/none.mp4", _dest, timeout=3)
    check("R13 下载失败不留 .mp4 / .part",
          (not _ok2) and (not os.path.exists(_dest))
          and (not os.path.exists(_dest + ".part")), (_ok2, _info2)[0])

    print("\n== 通过 %d / %d ==" % (len(PASS), len(PASS) + len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())