#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P27 自测: 组偏好分(priority) + Responses 图片透传   -- 2026-12-15

背景
----
1) 组偏好: auto 路由此前只按 out_max 适配度分档, 档内顺序完全由 round-robin
   决定。想让某个组"当首选"没有任何开关 —— 只能靠概率(实测 agnes 首 pick
   0.9%)。本批加入组/成员级 priority: **档内**按 priority 降序稳定排序,
   同档同级仍保留轮转随机性。
2) Responses 适配此前把 input_image/image_url 一律转成字面量 "[image]",
   上游根本没看到图, 视觉请求静默退化成纯文本。本批改为转成 chat 的
   image_url content part, 纯文本路径逐字不变。

A 组: priority 只影响档内顺序, 不跨档
B 组: 无 priority 时零副作用(顺序逐字不变)
C 组: 脏配置不崩
D 组: build_candidates 确实把组级 priority 注入到候选
E 组: Responses input_image -> image_url part (含 data:/detail/system 例外)
F 组: Responses 其余字段转换不被本批改坏

运行: python tests/selftest_p27_group_priority.py
"""
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "shared")):
    if p not in sys.path:
        sys.path.insert(0, p)

import capability_route as CR                                # noqa: E402
from core import protocols as P                              # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=None):
    if cond:
        PASS.append(name)
        print("PASS", name)
    else:
        FAIL.append(name)
        print("FAIL", name, "" if detail is None else repr(detail)[:400])


def M(model, out_max, group="g", prio=None, ctx=8192):
    m = {"model": model, "out_max": out_max, "ctx": ctx,
         "_group": {"name": group}, "_key_id": "k0"}
    if prio is not None:
        m["_priority"] = prio
    return m


def order(plan):
    return [m["model"] for m in plan["ranked"]]


# ---------------------------------------------------------------- A 档内优先
print("== A. priority 只改档内顺序, 不跨档 ==")
base = [
    M("small-hit", 4096, "kilo"),          # 装不下 16192 -> too_small
    M("fit-a", 65536, "ovh"),
    M("fit-b", 131072, "requesty"),
    M("unk-a", 0, "internai"),             # 未知 -> unknown 档
    M("agnes-hi", 65536, "agnes", prio=100),
]
p = CR.plan(base, "auto", 16192)
o = order(p)
check("A1 高优先级 fit 排第一", o[0] == "agnes-hi", o)
check("A2 selected 跟随", p["selected"] == "agnes::agnes-hi", p["selected"])
check("A3 同档同级保持入参顺序", o[1:3] == ["fit-a", "fit-b"], o)
check("A4 unknown 仍排在全部 fit 之后", o[3] == "unk-a", o)
check("A5 高优先级也不跨档(小模型垫底)", o[-1] == "small-hit", o)
check("A6 selected_priority 回传", p["selected_priority"] == 100, p.get("selected_priority"))

# unknown 档内的优先级也要生效
p = CR.plan([M("u1", 0, "a"), M("u2", 0, "b", prio=50)], "auto", 16192)
check("A7 unknown 档内按 priority", order(p) == ["u2", "u1"], order(p))

# 死局: 全都装不下, 仍按 priority best-effort, 不误杀
p = CR.plan([M("s1", 2048), M("s2", 4096, "agnes", prio=100)], "auto", 16192)
check("A8 deadlock 仍为 True", p["deadlock"] is True)
check("A9 deadlock 下 priority 依次序", order(p) == ["s2", "s1"], order(p))

# ---------------------------------------------------------------- B 零副作用
print("== B. 无 priority 时与改动前逐字一致 ==")
plain = [M("a", 65536), M("b", 0), M("c", 4096)]
p = CR.plan(plain, "auto", 8192)
check("B1 顺序不变", order(p) == ["a", "b", "c"], order(p))
check("B2 入参未被修改", [m["model"] for m in plain] == ["a", "b", "c"])
p = CR.plan(plain, "auto", 0)
check("B3 need=0 时 ranked 与入参全等", p["ranked"] == plain and p["reason"] == "no_budget")
p = CR.plan(plain, "b", 1000)
check("B4 点名路径不动候选池", order(p) == ["a", "b", "c"] and p["reason"] == "as_requested")

# ---------------------------------------------------------------- C 脏配置
print("== C. priority 脏值不崩 ==")
for bad in ("abc", None, "", [], {}):
    m = M("x", 65536)
    m["_priority"] = bad
    try:
        p = CR.plan([m, M("y", 65536)], "auto", 8192)
        ok = p["selected"] in ("g::x", "g::y")
    except Exception as e:                                  # noqa: BLE001
        ok = False
        p = {"err": repr(e)}
    check("C1 priority=%r 不抛且能选" % (bad,), ok, p)

# ---------------------------------------------------------------- D 注入
print("== D. build_candidates 注入组级 priority ==")
src = open(os.path.join(ROOT, "llm", "free_llm_gateway.py"),
           encoding="utf-8").read()


def func_body(name):
    i = src.find("def %s(" % name)
    if i < 0:
        return ""
    j = src.find("\ndef ", i + 1)
    return src[i:j if j > 0 else len(src)]


body = func_body("build_candidates")
check("D1 build_candidates 读组级 priority",
      bool(re.search(r'g\.get\("priority"\)', body)), body[:200])
check("D2 注入字段名 _priority", '"_priority"' in body)
check("D3 成员级优先于组级",
      bool(re.search(r'm\.get\("priority"\).{0,120}g\.get\("priority"\)', body, re.S)),
      "成员覆盖关系缺失")

# ---------------------------------------------------------------- E 图片透传
print("== E. Responses input_image -> image_url ==")
DATA_URI = "data:image/png;base64,AAAA"
req = P.to_openai({
    "model": "agnes-3.0-flash",
    "input": [{"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": "这两帧是什么颜色"},
        {"type": "input_image", "image_url": DATA_URI},
        {"type": "input_image", "image_url": "https://x.test/b.jpg", "detail": "high"},
    ]}],
}, "responses")
content = req["messages"][-1]["content"]
check("E1 图片变成 content 数组", isinstance(content, list), type(content).__name__)
imgs = [c for c in content if isinstance(c, dict) and c.get("type") == "image_url"]
check("E2 两张图都保留", len(imgs) == 2, imgs)
check("E3 data URI 原样保留", imgs and imgs[0]["image_url"]["url"] == DATA_URI, imgs[:1])
check("E4 http URL 原样保留",
      len(imgs) > 1 and imgs[1]["image_url"]["url"] == "https://x.test/b.jpg", imgs[1:])
check("E5 detail 透传", len(imgs) > 1 and imgs[1]["image_url"].get("detail") == "high")
texts = [c for c in content if isinstance(c, dict) and c.get("type") == "text"]
check("E6 文本段保留", bool(texts) and "这两帧是什么颜色" in texts[0]["text"], texts)

# 扁平 image_url part (部分 SDK 形态)
req = P.to_openai({"model": "auto", "input": [
    {"role": "user", "content": [{"type": "image_url",
                                  "image_url": {"url": "https://x.test/c.png"}}]},
]}, "responses")
c2 = req["messages"][-1]["content"]
check("E7 image_url 嵌套形态也转", isinstance(c2, list) and c2[0]["image_url"]["url"] == "https://x.test/c.png", c2)

# system 消息里的图不转数组
req = P.to_openai({"model": "auto", "input": [
    {"role": "system", "content": [{"type": "input_text", "text": "规则"},
                                   {"type": "input_image", "image_url": "https://x.test/d.png"}]},
]}, "responses")
c3 = req["messages"][0]["content"]
check("E8 system 里的图仍按文本展开", isinstance(c3, str) and "[image]" in c3, c3)

# ---------------------------------------------------------------- F 回归
print("== F. Responses 其余转换不受影响 ==")
req = P.to_openai({"model": "auto", "instructions": "你是编辑",
                   "input": "写三行", "max_output_tokens": 321,
                   "temperature": 0.3}, "responses")
check("F1 instructions -> system",
      req["messages"][0] == {"role": "system", "content": "你是编辑"}, req["messages"][:1])
check("F2 max_output_tokens -> max_tokens", req.get("max_tokens") == 321, req.get("max_tokens"))
check("F3 纯文本 input 仍是字符串",
      req["messages"][-1]["content"] == "写三行", req["messages"][-1])
check("F4 协议标记", req.get("_eg_protocol") == "responses", req.get("_eg_protocol"))

req = P.to_openai({"model": "auto", "input": [
    {"type": "function_call", "call_id": "call_1", "name": "f", "arguments": "{}"},
    {"type": "function_call_output", "call_id": "call_1", "output": "ok"},
]}, "responses")
check("F5 function_call -> assistant.tool_calls",
      req["messages"][0].get("tool_calls", [{}])[0].get("id") == "call_1", req["messages"][0])
check("F6 function_call_output -> role=tool",
      req["messages"][1].get("role") == "tool", req["messages"][1])

# 图片 + 工具混排时工具映射不受影响
req = P.to_openai({"model": "auto", "input": [
    {"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": "看图"},
        {"type": "input_image", "image_url": "https://x.test/e.png"}]},
    {"type": "function_call_output", "call_id": "c9", "output": {"a": 1}},
]}, "responses")
check("F7 图片与工具往返共存",
      isinstance(req["messages"][0]["content"], list)
      and req["messages"][1]["role"] == "tool"
      and json.loads(req["messages"][1]["content"]) == {"a": 1},
      req["messages"])

print("\n结果: PASS=%d FAIL=%d" % (len(PASS), len(FAIL)))
if FAIL:
    print("失败项: " + ", ".join(FAIL))
sys.exit(1 if FAIL else 0)
