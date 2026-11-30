# -*- coding: utf-8 -*-
"""P15 自测: 用 mock handle_chat 验证 _continuation_run 多轮拼接逻辑。

不依赖真实上游（免费池普遍不严格遵守 max_tokens，无法稳定触发 length），
直接把网关的 handle_chat 换成可控返回，断言：轮数、每轮预算、messages 累积、
内容拼接、usage 累加、reasoning 空内容放大重试、重启检测中止。
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "llm"))
sys.path.insert(0, os.path.join(ROOT, "shared"))

import free_llm_gateway as G  # noqa: E402

PASS = 0
FAIL = []


def ck(name, got, want):
    global PASS
    if got == want:
        PASS += 1
    else:
        FAIL.append("%s: got=%r want=%r" % (name, got, want))


def ok(name, cond):
    ck(name, bool(cond), True)


CFG = {"max_rounds": 6, "max_seconds": 60, "safety": 0, "cap": 100, "json_hint": True}
BASE = {"model": "auto", "messages": [{"role": "user", "content": "写JSON"}],
        "max_tokens": 2000}


def install_mock(chunks, finishes=None, reasoning_first=None):
    """替换 handle_chat；返回 calls 列表供断言。"""
    calls = []
    idx = [0]

    def fake(payload, handler):
        i = idx[0]
        idx[0] += 1
        chunk = chunks[min(i, len(chunks) - 1)]
        finish = (finishes[min(i, len(finishes) - 1)] if finishes
                  else ("length" if i < len(chunks) - 1 else "stop"))
        calls.append({"i": i, "max_tokens": payload["max_tokens"],
                      "nmsgs": len(payload["messages"]),
                      "last_assistant": next((m["content"] for m in reversed(payload["messages"])
                                              if m.get("role") == "assistant"), None)})
        u = {"prompt_tokens": 12, "completion_tokens": len(chunk),
             "total_tokens": 12 + len(chunk), "completion_tokens_details": {"reasoning_tokens": 0}}
        if reasoning_first is not None and i < reasoning_first:
            chunk = ""  # reasoning 吃光预算: content 空
            u["completion_tokens"] = 100
            u["completion_tokens_details"]["reasoning_tokens"] = 100
        return 200, {"choices": [{"message": {"role": "assistant", "content": chunk},
                                   "finish_reason": finish}], "usage": u}, "mock::m"

    G.handle_chat = fake
    G.LOG = None
    G.build_candidates = lambda: [{"out_max": 4096}]
    return calls


# ---------- 场景1: 3 轮拼接出完整 JSON ----------
chunks = ['{"episodes":[{"ep":1,', '"synopsis":"甲"},{"ep":2,', '"synopsis":"乙"}]}']
calls = install_mock(chunks)
st, body = G._continuation_run(BASE, None, CFG)
content = body["choices"][0]["message"]["content"]
meta = body["_eg_long"]
ck("s1-status", st, 200)
ck("s1-rounds", len(calls), 3)
ck("s1-meta-rounds", meta["rounds"], 3)
ok("s1-complete", meta["complete"] is True)
ck("s1-json", json.loads(content), {"episodes": [{"ep": 1, "synopsis": "甲"},
                                                 {"ep": 2, "synopsis": "乙"}]})
ck("s1-usage-ct", body["usage"]["completion_tokens"], sum(len(c) for c in chunks))
ck("s1-usage-pt", body["usage"]["prompt_tokens"], 36)
ck("s1-budgets", [c["max_tokens"] for c in calls], [100, 100, 100])
ck("s1-msgs", [c["nmsgs"] for c in calls], [1, 3, 3])  # partials 合并成一条 assistant，每轮固定 3 条
ok("s1-assistant-accum", calls[2]["last_assistant"] == "".join(chunks[:2]))
ck("s1-finish", body["choices"][0]["finish_reason"], "stop")

# ---------- 场景2: reasoning 吃光预算 -> 放大重试 ----------
calls = install_mock(["FINAL-JSON"], reasoning_first=1)
st, body = G._continuation_run(BASE, None, CFG)
ck("s2-status", st, 200)
ok("s2-retried", len(calls) >= 2)
ok("s2-grew", calls[1]["max_tokens"] > calls[0]["max_tokens"])
ck("s2-content", body["choices"][0]["message"]["content"], "FINAL-JSON")

# ---------- 场景3: max_rounds 截断 ----------
calls = install_mock(["a", "b", "c", "d", "e", "f", "g", "h"],
                     finishes=["length"] * 8)
st, body = G._continuation_run(BASE, None, {"max_rounds": 3, "max_seconds": 60,
                                            "safety": 0, "cap": 100, "json_hint": True})
ck("s3-status", st, 200)
ck("s3-rounds", len(calls), 3)
ck("s3-merged", body["choices"][0]["message"]["content"], "abc")
ok("s3-incomplete", body["_eg_long"]["complete"] is False)

# ---------- 场景4: 首轮失败 -> 原样返回错误 ----------
def fail_once(payload, handler):
    return 429, {"error": {"message": "rate limited", "code": "x"}}, "mock::bad"

G.handle_chat = fail_once
st, body = G._continuation_run(BASE, None, CFG)
ck("s4-status", st, 429)
ck("s4-error", body["error"]["code"], "x")

# ---------- 场景5: 重启检测中止（模型重写前文，前缀需 >=16 字符才触发） ----------
_restart = '{"episodes":[{"ep":1,"synopsis":"这是很长的前缀内容"'
calls = install_mock([_restart, _restart, _restart])
st, body = G._continuation_run(BASE, None, {"max_rounds": 6, "max_seconds": 60,
                                            "safety": 0, "cap": 100, "json_hint": True})
ok("s5-stopped-on-restart", len(calls) <= 3)  # 允许偶发一次重合，连续 2 次才中止
ok("s5-restarts-counted", body["_eg_long"]["restarts"] >= 2)
ok("s5-merged-something", bool(body["choices"][0]["message"]["content"]))

print("P15 rounds mock: %d passed, %d failed" % (PASS, len(FAIL)))
for f in FAIL:
    print("  FAIL", f)
sys.exit(1 if FAIL else 0)
