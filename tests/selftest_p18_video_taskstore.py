#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自测: 视频任务落盘 + 重启续跑 + 轮询调度 (批 3)  -- 2026-12-06
================================================================
完全离线:
  * 不起上游、不起 HTTP 服务
  * 用临时目录当 TASK_DIR, 不碰线上 enh_state
  * 线程池用假 executor, 只验证"同一任务两轮只提交一次"

覆盖:
  P1  _new_task 立即落盘
  P2  _update_task 把 upstream_task_id / status 写进文件
  P3  清空内存后 get_task 仍能读到(读盘兜底)
  P4  _load_tasks 把任务读回内存(模拟重启)
  P5  超过 task_keep_hours 的任务在 _load_tasks 时被清掉
  P6  _prune_tasks 只清终态、不动在途任务
  P7  processing 任务在重启后仍是 processing(可被轮询接续)
  P8  _poll_tick 同一任务两轮只提交一次(in-flight 去重)
  P9  _poll_tick 任务超时被置 failed 且不提交
"""
import importlib.util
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


class FakeExec:
    """记录被提交的函数, 不真跑线程。"""

    def __init__(self):
        self.jobs = []

    def submit(self, fn):
        self.jobs.append(fn)
        return None


def main():
    v = load_mod("video_gateway_p18", "video/video-gateway.py")

    tmp = tempfile.mkdtemp(prefix="p18task_")
    v.TASK_DIR = tmp
    v.CFG = {"task_keep_hours": 168, "task_max_wait_sec": 3600,
             "poll_workers": 4, "poll_interval_sec": 1}
    v.LOG = None
    v.ACT = None
    v.KEY_STATS = None
    v._async_video_hook = lambda task: None
    with v.TASKS_LOCK:
        v.TASKS.clear()

    member = {"model": "agnes-video-2.5-flash", "_group": {"name": "agnes"},
              "_key_id": "main"}

    # P1 落盘
    t = v._new_task({"prompt": "一只猫", "model": "auto"}, member)
    tid = t["id"]
    p1 = os.path.isfile(os.path.join(tmp, tid + ".json"))
    check("P1 _new_task 立即落盘", p1, os.listdir(tmp))

    # P2 更新落盘
    v._update_task(tid, status="processing", upstream_task_id="up_abc", progress=35)
    with open(os.path.join(tmp, tid + ".json"), "r", encoding="utf-8") as f:
        import json
        disk = json.load(f)
    check("P2 status/upstream_task_id/progress 都写进文件",
          disk.get("status") == "processing" and disk.get("upstream_task_id") == "up_abc"
          and disk.get("progress") == 35, disk)

    # P3 读盘兜底
    with v.TASKS_LOCK:
        v.TASKS.pop(tid, None)
    got = v.get_task(tid)
    check("P3 内存清空后 get_task 仍能读到", bool(got) and got.get("upstream_task_id") == "up_abc",
          got)

    # P4 重启回读
    with v.TASKS_LOCK:
        v.TASKS.clear()
    n = v._load_tasks()
    with v.TASKS_LOCK:
        in_mem = v.TASKS.get(tid)
    check("P4 _load_tasks 读回任务", n == 1 and bool(in_mem), "loaded=%s" % n)

    # P7 在途任务重启后仍可续跑
    check("P7 重启后 processing 任务仍是 processing",
          (in_mem or {}).get("status") == "processing", (in_mem or {}).get("status"))

    # P6 只清终态
    t2 = v._new_task({"prompt": "在途"}, member)
    v._update_task(t2["id"], status="processing")
    t3 = v._new_task({"prompt": "已完成"}, member)
    v._update_task(t3["id"], status="completed")
    old = int(time.time()) - 400 * 24 * 3600
    # 直接改时间戳: _update_task 会强制刷新 updated_at, 用它造不出"过期"任务
    with v.TASKS_LOCK:
        v.TASKS[t3["id"]]["created_at"] = old
        v.TASKS[t3["id"]]["updated_at"] = old
        snap3 = dict(v.TASKS[t3["id"]])
    v._persist_task(snap3)
    killed = v._prune_tasks()
    check("P6 _prune_tasks 清掉过期终态、保留在途",
          v.get_task(t3["id"]) is None and v.get_task(t2["id"]) is not None,
          "killed=%s" % killed)

    # P5 过期任务在 _load_tasks 阶段被清掉
    import json
    stale = {"id": "vt_stale000000001", "status": "completed", "created_at": old,
             "updated_at": old, "model": "m", "group": "g"}
    with open(os.path.join(tmp, "vt_stale000000001.json"), "w", encoding="utf-8") as f:
        json.dump(stale, f)
    with v.TASKS_LOCK:
        v.TASKS.clear()
    v._load_tasks()
    check("P5 超过保留期的任务不再读回(且删除文件)",
          v.get_task("vt_stale000000001") is None
          and not os.path.isfile(os.path.join(tmp, "vt_stale000000001.json")))

    # P8 轮询去重
    with v.TASKS_LOCK:
        v.TASKS.clear()
    tp = v._new_task({"prompt": "轮询"}, member)
    v._update_task(tp["id"], status="processing", upstream_task_id="up_1")
    ex = FakeExec()
    inflight, lk = set(), __import__("threading").Lock()
    now = int(time.time())
    n1 = v._poll_tick(ex, inflight, lk, now)
    n2 = v._poll_tick(ex, inflight, lk, now)   # 上一轮还没跑完 -> 不应重复提交
    check("P8 同一任务两轮只提交一次", n1 == 1 and n2 == 0 and len(ex.jobs) == 1,
          "n1=%s n2=%s jobs=%s" % (n1, n2, len(ex.jobs)))

    # P9 超时任务不提交
    with v.TASKS_LOCK:
        v.TASKS.clear()
    to = v._new_task({"prompt": "超时"}, member)
    v._update_task(to["id"], status="processing", upstream_task_id="up_2",
                   created_at=int(time.time()) - 9999)
    ex2 = FakeExec()
    v._poll_tick(ex2, set(), lk, int(time.time()))
    check("P9 超过 task_max_wait_sec 的任务直接 failed、不提交",
          len(ex2.jobs) == 0 and (v.get_task(to["id"]) or {}).get("status") == "failed",
          (v.get_task(to["id"]) or {}).get("status"))

    shutil.rmtree(tmp, ignore_errors=True)

    print("\n===== 结果: %d passed, %d failed =====" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败项: " + ", ".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())