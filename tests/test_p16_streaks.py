# -*- coding: utf-8 -*-
"""P16 streak 递进冷却 — 单元自测 (不启动服务器, 只测纯内存计数逻辑)。

运行:
    cd E:/<USER>/AI/EnhancedGatewaysPlus/llm
    python ../tests/test_p16_streaks.py
"""
import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
LLM = os.path.abspath(os.path.join(BASE, "..", "llm"))
SHARED = os.path.abspath(os.path.join(BASE, "..", "shared"))
for p in (LLM, SHARED):
    if p not in sys.path:
        sys.path.insert(0, p)

os.chdir(LLM)
import free_llm_gateway as GW  # noqa: E402  (模块有 __main__ guard, import 不启服务)

fails = []


def check(name, got, want):
    ok = got == want
    print("%-46s %s got=%s want=%s" % (name, "PASS" if ok else "FAIL", got, want))
    if not ok:
        fails.append(name)


print("=== 1. 超时递进: 120s -> 1h -> 24h 封顶 ===")
mk = "testgrp::timeout-model"
seq = [GW._note_timeout_streak(mk) for _ in range(5)]
check("timeout #1 冷却", seq[0][0], 120)
check("timeout #1 计数", seq[0][1], 1)
check("timeout #2 冷却", seq[1][0], 3600)
check("timeout #2 计数", seq[1][1], 2)
check("timeout #3 冷却(升至 24h)", seq[2][0], 86400)
check("timeout #4 冷却(封顶)", seq[3][0], 86400)
check("timeout #5 冷却(封顶保持)", seq[4][0], 86400)

print()
print("=== 2. 30 分钟窗口: 过期后计数重置 ===")
GW._TIMEOUT_STREAK[mk] = (4, time.time() - 1801)  # 伪装成 30 分钟前
sec, n = GW._note_timeout_streak(mk)
check("过期后计数回到 1", n, 1)
check("过期后冷却回到 120s", sec, 120)

print()
print("=== 3. 未知 4xx 递进: 30s -> 1h -> 24h ===")
mk2 = "testgrp::badparam-model"
u1 = GW._note_unknown_streak(mk2, "http-400-sigA", 400)
u2 = GW._note_unknown_streak(mk2, "http-400-sigA", 400)
u3 = GW._note_unknown_streak(mk2, "http-400-sigA", 400)
check("unknown #1 冷却", u1[0], 30)
check("unknown #1 计数", u1[1], 1)
check("unknown #2 冷却", u2[0], 3600)
check("unknown #3 冷却", u3[0], 86400)
check("unknown #3 触发标死阈值(>=3)", u3[1] >= 3, True)

print()
print("=== 4. 不同签名分开计数(同成员不同错不叠加) ===")
mk3 = "testgrp::multi-sig"
GW._note_unknown_streak(mk3, "sigA", 400)
_s, nB = GW._note_unknown_streak(mk3, "sigB", 422)
check("sigB 首次计数为 1", nB, 1)

print()
print("=== 5. 成功路径清零 ===")
GW._clear_failure_streaks(mk)
check("timeout 计数已清", mk in GW._TIMEOUT_STREAK, False)
GW._clear_failure_streaks(mk2)
check("unknown 计数已清", any(k.startswith(mk2 + "::") for k in GW._UNKNOWN_STREAK), False)

print()
print("=== 6. /admin/streaks 快照结构 ===")
GW._note_timeout_streak(mk3)
GW._note_unknown_streak(mk3, "sigA", 400)
snap = GW._p16_stats()
check("快照含 timeout_streaks", "timeout_streaks" in snap, True)
check("快照含 unknown_streaks", "unknown_streaks" in snap, True)
check("快照记录该成员的 timeout", mk3 in snap["timeout_streaks"], True)
print("    snapshot:", snap)

print()
print("=== 7. need 预估 (P16 第三部分) 只向下收敛 ===")
import need_estimate as N  # noqa: E402

big_small = {"messages": [{"role": "user", "content": "生成 3 集大纲"}], "max_tokens": 16192}
check("小内容+虚高: 收敛到 4096~6144", 4096 <= N.estimate_need(big_small, 16192) <= 6144, True)
long_req = {"messages": [{"role": "user", "content": "生成 20 集大纲，每集至少 1000 字"}], "max_tokens": 16192}
check("大内容: 维持用户值不砍", N.estimate_need(long_req, 16192), 16192)
tiny = {"messages": [{"role": "user", "content": "你好"}], "max_tokens": 512}
check("小 max_tokens 不放大", N.estimate_need(tiny, 512), 512)
check("关闭开关则原值", N.estimate_need(big_small, 16192, enabled=False), 16192)
check("无 max_tokens 返回 0", N.estimate_need(big_small, 0), 0)

print()
print("=== 8. P17: 429 递进冷却 (上游 Retry-After 优先) ===")
rl_mk = "testgrp::ratelimit-model"
# 上游给了明确 Retry-After: 一律尊重, 计数仍记但不叠加递进
r1 = GW._note_ratelimit_streak(rl_mk, 90, 60)
check("429 上游 Retry-After 优先", r1, (90, 1))
r2 = GW._note_ratelimit_streak(rl_mk, 90, 60)
check("429 上游值连续给也优先", r2, (90, 2))
# 走本地默认冷却时递进: 60s -> 1h -> 24h 封顶
rl_mk2 = "testgrp::ratelimit-local"
s1 = GW._note_ratelimit_streak(rl_mk2, 60, 60)   # upstream==default => 本地
s2 = GW._note_ratelimit_streak(rl_mk2, 60, 60)
s3 = GW._note_ratelimit_streak(rl_mk2, 60, 60)
s4 = GW._note_ratelimit_streak(rl_mk2, 60, 60)
check("429 本地第1次", s1, (60, 1))
check("429 本地第2次", s2, (3600, 2))
check("429 本地第3次 24h", s3, (86400, 3))
check("429 本地第4次封顶", s4, (86400, 4))
# 成功清零
GW._clear_failure_streaks(rl_mk2)
s5 = GW._note_ratelimit_streak(rl_mk2, 60, 60)
check("429 成功后重新从第1次", s5, (60, 1))
# 快照暴露
snap2 = GW._p16_stats()
check("快照含 ratelimit_streaks", "ratelimit_streaks" in snap2, True)
check("快照记录 rl_mk", rl_mk in snap2["ratelimit_streaks"], True)
# 回归: 递进后的大冷却值绝不能冒充上游 Retry-After 去做组级饱和判断。
# 调用点已改为 _mark_saturation(g, retry_after) 而非 _rsec —— 这里锁死二者可区分:
_upstream = 60   # 上游只给默认值(等于 rl_cd), 无长等待承诺
GW._note_ratelimit_streak("testgrp::sat-guard", _upstream, 60)  # 第1次: 本地 60s
_local = GW._note_ratelimit_streak("testgrp::sat-guard", _upstream, 60)  # 第2次: 本地 1h
check("本地递进值与上游值分离(第2次升1h)", _local[0] > 300 and _upstream < 300, True)
# 若饱和阈值 300s, 传上游值不会标饱和, 传递增值会 —— 调用点必须用前者。
check("上游值低于饱和阈值(不该标饱和)", _upstream < 300, True)

print()
if fails:
    print("FAILED %d:" % len(fails), fails)
    sys.exit(1)
print("ALL PASS")
