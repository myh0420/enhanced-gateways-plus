#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P14 自测: 按输出需求自动选模型 (auto 别名 / 点名降级 / 死局报错).

纯函数测试 + 模拟网关插入点, 不发真实上游请求。
运行: python tools/selftest_p14_capability_route.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "shared"))

import capability_route as CR

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  OK  %s" % name)
    else:
        FAIL += 1
        print("  FAIL %s %s" % (name, detail))


def M(model, out_max, group="g"):
    return {"model": model, "out_max": out_max,
            "_group": {"name": group}, "_key_id": "k0"}


# 候选池: 一个装不下(agnes 4096)、两个装得下、一个未知、一个更小
CANDS = [
    M("agnes-2.5-flash", 4096, "agnes"),
    M("big-a", 262144, "ovh"),
    M("big-b", 65536, "requesty"),
    M("unknown-x", 0, "internai"),
    M("tiny", 1024, "kilo"),
]

print("== A. is_auto 别名识别 ==")
for v in ("auto", "AUTO", " auto ", "auto:long", "none", "default", "", None):
    check("is_auto(%r)=True" % v, CR.is_auto(v))
for v in ("agnes-2.5-flash", "big-a", "fusion", "auto-model"):
    check("is_auto(%r)=False" % v, not CR.is_auto(v))

print("== B. auto 别名: 按 out_max 适配度重排 ==")
p = CR.plan(CANDS, "auto", 16192)
check("reason=auto_capability", p["reason"] == "auto_capability", p["reason"])
check("auto=True", p["auto"] is True)
check("不降级", p["downgraded"] is False)
check("未死局", p["deadlock"] is False)
check("首选是装得下的 big-a", p["selected"] == "ovh::big-a", p["selected"])
order = [m["model"] for m in p["ranked"]]
check("fit 组内部保持原顺序 big-a,big-b", order[:2] == ["big-a", "big-b"], order)
check("unknown 排第3", order[2] == "unknown-x", order)
check("too_small 垫底 agnes,tiny", order[3:] == ["agnes-2.5-flash", "tiny"], order)
check("不修改入参列表", [m["model"] for m in CANDS][:2] == ["agnes-2.5-flash", "big-a"])

print("== C. 点名装得下: 零副作用 ==")
p = CR.plan(CANDS, "big-b", 1000)
check("reason=as_requested", p["reason"] == "as_requested", p["reason"])
check("candidates 原样", [m["model"] for m in p["ranked"]] == [m["model"] for m in CANDS])
check("未降级", p["downgraded"] is False)

print("== D. 点名装不下: 安全降级 ==")
p = CR.plan(CANDS, "agnes-2.5-flash", 16192)
check("reason=output_budget_downgrade", p["reason"] == "output_budget_downgrade", p["reason"])
check("downgraded=True", p["downgraded"] is True)
check("auto=False", p["auto"] is False)
check("降级后首选装得下", p["selected"] == "ovh::big-a", p["selected"])
check("未死局", p["deadlock"] is False)

print("== E. 死局: 全部已知且都装不下 ==")
SMALL = [M("a", 4096), M("b", 8192), M("c", 2048)]
p = CR.plan(SMALL, "auto", 16192)
check("deadlock=True", p["deadlock"] is True)
check("fit=0", p["fit"] == 0, p["fit"])
check("ranked 保持原顺序(best-effort)", [m["model"] for m in p["ranked"]] == ["a", "b", "c"])
p2 = CR.plan(SMALL, "a", 16192)
check("点名死局也降级", p2["reason"] == "output_budget_downgrade" and p2["deadlock"] is True)

print("== F. 有未知成员时不是死局 ==")
MIX = [M("a", 4096), M("unk", 0)]
p = CR.plan(MIX, "auto", 16192)
check("deadlock=False (unknown 放行)", p["deadlock"] is False)
check("fit>=1", p["fit"] >= 1, p["fit"])

print("== G. 边界: 未声明 max_tokens / hard 开关 ==")
p = CR.plan(CANDS, "auto", 0)
check("need=0 时 no_budget 原样", p["reason"] == "no_budget" and p["ranked"] == CANDS)
p = CR.plan(CANDS, "agnes-2.5-flash", 16192, hard=False)
check("hard=False 时不降级", p["reason"] == "as_requested" and p["downgraded"] is False)
p = CR.plan([], "auto", 16192)
check("空候选池不崩", p["ranked"] == [] and p["selected"] is None)

print("== H. 5集大纲(8192) 与 10集大纲(16192) 都能选中 ==")
for need in (8192, 16192):
    p = CR.plan(CANDS, "auto", need)
    cap = next((m for m in p["ranked"] if m["model"] == p["selected"].split("::")[-1]), None)
    check("need=%d 首选 out_max>=need" % need, bool(cap) and cap["out_max"] >= need)

print("\n结果: PASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
