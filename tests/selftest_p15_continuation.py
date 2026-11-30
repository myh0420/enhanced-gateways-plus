# -*- coding: utf-8 -*-
"""P15 自测: 长输出续写拼接纯函数 + 多轮模拟（不依赖网关运行）。"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "shared"))

import continuation as C  # noqa: E402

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


# ---------- parse ----------
ck("parse-none", C.parse({}), None)
ck("parse-none-header", C.parse({}, {"X-EG-Long-Output": ""}), None)
ck("parse-off-header", C.parse({}, {"X-EG-Long-Output": "0"}), None)
ck("parse-false-header", C.parse({}, {"X-EG-Long-Output": "false"}), None)
ck("parse-unknown-header", C.parse({}, {"X-EG-Long-Output": "maybe"}), None)
ck("parse-on-header", C.parse({}, {"X-EG-Long-Output": "1"})["enabled"], True)
ck("parse-on-yes", C.parse({}, {"x-eg-long-output": "yes"})["enabled"], True)
ck("parse-on-body-bool", C.parse({"long_output": True}, {})["enabled"], True)
ck("parse-on-body-dict", C.parse({"long_output": {"max_rounds": 3}}, {})["max_rounds"], 3)
ck("parse-off-body", C.parse({"long_output": False}, {}), None)
d = C.parse({}, {"X-EG-Long-Output": "1", "X-EG-Long-Max-Rounds": "99",
                 "X-EG-Long-Max-Seconds": "5", "X-EG-Long-Safety": "-10",
                 "X-EG-Long-Cap": "999999"})
ck("parse-bound-rounds", d["max_rounds"], 20)
ck("parse-bound-seconds", d["max_seconds"], 30)
ck("parse-bound-safety", d["safety"], 0)
ck("parse-bound-cap", d["cap"], 262144)
ck("parse-header-over-body", C.parse({"long_output": {"max_rounds": 9}},
                                     {"X-EG-Long-Max-Rounds": "2"})["max_rounds"], 2)
ck("parse-jsonhint-off", C.parse({}, {"X-EG-Long-Output": "1",
                                      "X-EG-Long-JSON-Hint": "0"})["json_hint"], False)
ck("parse-jsonhint-default", C.parse({}, {"X-EG-Long-Output": "1"})["json_hint"], True)

# ---------- round_budget ----------
cfg = {"safety": 128, "cap": 32768}
cands = [{"out_max": 4096}, {"out_max": 8192}, {"out_max": 0}]
ck("budget-fit", C.round_budget(cands, 16192, cfg), 8064)
ck("budget-small-need", C.round_budget(cands, 100, cfg), 100)
ck("budget-unknown", C.round_budget([{"out_max": 0}], 5000, cfg), 2048)
ck("budget-cap", C.round_budget([{"out_max": 262144}], 50000, cfg), 32768)
ck("budget-explicit-small-cap", C.round_budget([{"out_max": 262144}], 5000,
                                               {"safety": 0, "cap": 400}), 400)
ck("budget-zero-need", C.round_budget(cands, 0, cfg), 8064)
ck("budget-negative", C.round_budget(cands, -5, cfg), 8064)
ck("budget-floor", C.round_budget([{"out_max": 200}], 5000, cfg), 512)

# ---------- build_messages ----------
base = [{"role": "user", "content": "写大纲"}]
m0 = C.build_messages(base, [], cfg)
ck("msg-no-partial", len(m0), 1)
ok("msg-base-unchanged", m0[0] == base[0] and m0[0] is not base[0])
m1 = C.build_messages(base, ["前半", "后半"], {"json_hint": True})
ck("msg-count", len(m1), 3)
ck("msg-assistant", m1[1]["content"], "前半后半")
ok("msg-continue-prompt", "接着输出" in m1[2]["content"])
ok("msg-json-hint", "JSON" in m1[2]["content"])
m2 = C.build_messages(base, ["前半"], {"json_hint": False})
ok("msg-json-hint-off", "如果断点在 JSON 字符串中间" not in m2[2]["content"])

# ---------- extract ----------
body_msg = {"choices": [{"message": {"content": "ABC"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
ck("extract-msg", C.extract(body_msg), ("ABC", "length", body_msg["usage"]))
body_plain = {"choices": [{"content": "XYZ", "finish_reason": "stop"}]}
ck("extract-plain", C.extract(body_plain)[:2], ("XYZ", "stop"))
body_list = {"choices": [{"message": {"content": [{"type": "text", "text": "a"},
                                                   {"type": "text", "text": "b"}]}}]}
ck("extract-list", C.extract(body_list)[0], "ab")
ck("extract-empty", C.extract({}), ("", "", {}))

# ---------- merge_usage ----------
u = C.merge_usage([{"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                   {"prompt_tokens": 20, "completion_tokens": 7, "total_tokens": 27}])
ck("usage-prompt", u["prompt_tokens"], 30)
ck("usage-completion", u["completion_tokens"], 12)
ck("usage-total", u["total_tokens"], 42)
ck("usage-empty", C.merge_usage([]), {})

# ---------- restart ----------
ok("restart-same", C.looks_like_restart('{"episodes":[{"ep":1', '{"episodes":[{"ep":1'))
ok("restart-short", not C.looks_like_restart("short", "short"))
ok("restart-diff", not C.looks_like_restart('{"episodes":[{"ep":1', ',"ep":2}'))

# ---------- should_continue ----------
ck("cont-length", C.should_continue("length", "abc", 1, cfg, True), True)
ck("cont-stop", C.should_continue("stop", "abc", 1, cfg, True), False)
ck("cont-empty", C.should_continue("length", "", 1, cfg, True), False)
ck("cont-deadline", C.should_continue("length", "abc", 1, cfg, False), False)
ck("cont-maxrounds", C.should_continue("length", "abc", 6, cfg, True), False)
ck("cont-round1", C.should_continue("length", "abc", 1, {"max_rounds": 1}, True), False)

# ---------- make_body ----------
tmpl = {"choices": [{"message": {"role": "assistant", "content": "OLD"},
                     "finish_reason": "length"}],
        "model": "auto", "usage": {"prompt_tokens": 1}}
mb = C.make_body(tmpl, "NEWALL", {"total_tokens": 99}, {"rounds": 3})
ck("body-content", mb["choices"][0]["message"]["content"], "NEWALL")
ck("body-finish", mb["choices"][0]["finish_reason"], "stop")
ck("body-usage", mb["usage"], {"total_tokens": 99})
ck("body-meta", mb["_eg_long"]["rounds"], 3)
ok("body-template-untouched", tmpl["choices"][0]["message"]["content"] == "OLD")
mb2 = C.make_body({"choices": [{"content": "OLD", "finish_reason": "length"}]}, "NEW", {}, {})
ck("body-plain-content", mb2["choices"][0]["content"], "NEW")
mb3 = C.make_body({}, "ONLY", {}, {})
ck("body-no-choices", mb3["choices"][0]["message"]["content"], "ONLY")

# ---------- meta_header ----------
ck("header", C.meta_header({"rounds": 4, "completion_tokens": 1234}),
   "rounds=4;tokens=1234;merged=1")
ck("header-none", C.meta_header(None), None)

# ---------- 模拟多轮拼接（验证核心算法，不依赖网关） ----------
def simulate(chunks, max_rounds=6):
    partials, usages = [], []
    for i, ch in enumerate(chunks):
        finish = "length" if i < len(chunks) - 1 else "stop"
        partials.append(ch)
        usages.append({"prompt_tokens": 10, "completion_tokens": len(ch),
                       "total_tokens": 10 + len(ch)})
        if not C.should_continue(finish, ch, i + 1, {"max_rounds": max_rounds}, True):
            break
    merged = "".join(partials)
    return C.make_body(chunks and {"choices": [{"message": {"role": "assistant", "content": ""},
                                                "finish_reason": "length"}], "usage": {}} or {},
                       merged, C.merge_usage(usages),
                       {"rounds": len(partials), "completion_tokens": len(merged)})

sim = simulate(['{"episodes":[{"ep":1,', '"synopsis":"测试"},',
                '{"ep":2,"synopsis":"测试2"}],"beats":[]}'])
ok("sim-rounds", sim["_eg_long"]["rounds"] == 3)
ok("sim-json-parseable", isinstance(__import__("json").loads(sim["choices"][0]["message"]["content"]), dict))
ck("sim-finish", sim["choices"][0]["finish_reason"], "stop")
ck("sim-tokens", sim["usage"]["completion_tokens"], len(sim["choices"][0]["message"]["content"]))

sim2 = simulate(["part1", "part2", "part3"], max_rounds=2)
ok("sim-maxrounds-cap", sim2["_eg_long"]["rounds"] == 2)
ck("sim-merged-two", sim2["choices"][0]["message"]["content"], "part1part2")

print("P15 selftest: %d passed, %d failed" % (PASS, len(FAIL)))
for f in FAIL:
    print("  FAIL", f)
sys.exit(1 if FAIL else 0)
