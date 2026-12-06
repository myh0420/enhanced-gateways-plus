#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自测: 额度预扣释放 + 每日额度账本 (批 5)  -- 2026-12-07
====================================================================
A 组  novai_quota.release: 预扣能退回、退到 0 不为负、未知桶不炸
B 组  quota_ledger: 按天/按组累计、缺失日期补空、落盘
C 组  网关结算: 请求失败退回预扣、请求成功保留、无预扣不产生负数

完全离线: 所有文件路径都指到临时目录, 不碰真实额度状态。
"""
import importlib.util
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "shared"), os.path.join(ROOT, "llm")):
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


TMP = tempfile.mkdtemp(prefix="eg_p21_")

# ---------------------------------------------------------------- A: release
import novai_quota as NQ                                  # noqa: E402

NQ.QUOTA_FILE = os.path.join(TMP, "novai-daily.json")

ok, _msg, used, limit = NQ.reserve("text_image", 1)
check("A1 reserve 成功且计数=1", ok and used == 1 and limit == 10, (ok, used, limit))

ok, _msg, used, _limit = NQ.release("text_image", 1)
check("A2 release 后计数回到 0", ok and used == 0, (ok, used))

ok, _msg, used, _limit = NQ.release("text_image", 1)
check("A3 反复 release 不产生负数", ok and used == 0, (ok, used))

ok, _msg, used, _limit = NQ.release("no_such_bucket", 1)
check("A4 未知桶 release 不抛异常", ok and used == 0, (ok, used))

NQ.reserve("video", 3)
ok, _msg, used, _limit = NQ.release("video", 1)
check("A5 多扣一次只退 1", used == 2, used)
ok, _msg, used, _limit = NQ.release("video", 99)
check("A6 超额释放下限为 0", used == 0, used)

# ---------------------------------------------------------------- B: ledger
spec = importlib.util.spec_from_file_location(
    "quota_ledger_t", os.path.join(ROOT, "shared", "quota_ledger.py"))
QL = importlib.util.module_from_spec(spec)
spec.loader.exec_module(QL)
QL.PATH = os.path.join(TMP, "quota-daily.json")
QL._days = {}
QL._loaded = True
QL._dirty = 0

QL.bump("rl", "novai")
QL.bump("rl", "novai")
QL.bump("quota", "novai")
QL.bump("sat", "ovhcloud")

snap = QL.snapshot(1)
today = snap[0]
check("B1 当天 novai 计到 rl=2/quota=1",
      today["groups"].get("novai") == {"rl": 2, "quota": 1}, today["groups"])
check("B2 合计 = rl+quota+sat", today["totals"]["all"] == 4, today["totals"])
snap7 = QL.snapshot(7)
check("B3 snapshot(7) 返回 7 天且缺失日期补空",
      len(snap7) == 7 and snap7[1]["groups"] == {}, [d["date"] for d in snap7])

QL.flush(force=True)
with open(QL.PATH, "r", encoding="utf-8") as f:
    raw = json.load(f)
check("B4 flush 落盘且结构正确",
      raw.get(today["date"], {}).get("novai", {}).get("rl") == 2, raw)

# 账本写盘节流: 未到阈值时 bump 不应立刻写文件
QL._dirty = 0
before = os.path.getmtime(QL.PATH)
time.sleep(0.05)
QL.bump("rl", "kilo")
check("B5 节流: 单次 bump 不立刻落盘",
      os.path.getmtime(QL.PATH) == before, os.path.getmtime(QL.PATH))

QL.KEEP_DAYS = 3
QL._days = {"2000-01-01": {"x": {"rl": 1}}, "2000-01-02": {"x": {"rl": 1}},
            "2000-01-03": {"x": {"rl": 1}}, "2000-01-04": {"x": {"rl": 1}}}
QL._prune_locked()
check("B6 超期日期被裁掉", "2000-01-01" not in QL._days and len(QL._days) == 3,
      sorted(QL._days))

# ---------------------------------------------------------------- C: settle
os.environ["EG_QUOTA_LEDGER"] = os.path.join(TMP, "quota-daily.json")
import free_llm_gateway as M                               # noqa: E402

M.QUOTA.QUOTA_FILE = os.path.join(TMP, "novai-c.json")


class FakeHandler(object):
    def __init__(self, status):
        self._eg_status_first = status


def _used(bucket="text_image"):
    return M.QUOTA.peek(bucket)[0]


# C1: 预扣 + 500 -> 退回
M._REQ_CHARGES.buckets = []
M.QUOTA.reserve("text_image", 1)
M._charge_note("text_image")
before = _used()
M._settle_req_charges(FakeHandler(500))
check("C1 失败请求退回预扣", _used() == max(0, before - 1), (before, _used()))

# C2: 预扣 + 200 -> 保留
M._REQ_CHARGES.buckets = []
M.QUOTA.reserve("text_image", 1)
M._charge_note("text_image")
before = _used()
M._settle_req_charges(FakeHandler(200))
check("C2 成功请求保留预扣", _used() == before, (before, _used()))

# C3: 同一请求重复记账只扣一次, 也只退一次
M._REQ_CHARGES.buckets = []
M.QUOTA.reserve("text_image", 1)
M._charge_note("text_image")
M._charge_note("text_image")
check("C3 同请求同桶去重", M._REQ_CHARGES.buckets == ["text_image"],
      M._REQ_CHARGES.buckets)
before = _used()
M._settle_req_charges(FakeHandler(504))
check("C3b 去重后只退一次", _used() == max(0, before - 1), (before, _used()))

# C4: 没预扣 + 失败 -> 不会把计数推成负数
M._REQ_CHARGES.buckets = []
before = _used()
M._settle_req_charges(FakeHandler(429))
check("C4 无预扣时结算不产生负数", _used() == before, (before, _used()))

# C5: 流式语义 - 只认第一个响应码
from http.server import BaseHTTPRequestHandler                # noqa: E402
check("C5 Handler 覆写了 send_response (记录首个状态码)",
      M.Handler.send_response is not BaseHTTPRequestHandler.send_response)

print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
sys.exit(1 if FAIL else 0)