#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""P8 回归自测: 上游「4xx 报内部故障」要单独处理。

真实触发(2026-11-24 20:2x, modelscope):
    HTTP 400 {"error":{"message":"routed_dp_rank=2 out of range [0, 1)",
                       "type":"invalid_request_error","code":"invalid_request"}}
请求体合规, 是上游把请求派到了不存在的并行实例上。旧代码把它当「其它 4xx」,
只冷却 30s 且无任何止损, 同组其它成员还会被逐个撞。

覆盖:
  A. 分类器: 认路由/实例故障, 不认真正的参数错
  B. 冷却: 首次 upstream_fault, 连犯翻倍并封顶
  C. 接线: fallback 链命中后继续下一个成员, 且冷却值正确
  D. 组级止损: 同组命中达阈值后本次请求跳过该组其余成员
  E. 探测分类: 面板测试按钮显示 UPSTREAM 而不是 ERROR
  F. 边界: body 过大(400) / 参数错(400) 不被误判为上游故障
供 CI / 手工复跑: python tools/selftest_p8_upstream_fault.py
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "llm"))
sys.path.insert(0, os.path.join(ROOT, "shared"))

PASS, FAIL = [], []


def check(name, ok, detail=""):
    if ok:
        PASS.append(name)
        print("  [ok] %s" % name)
    else:
        FAIL.append(name)
        print("  [FAIL] %s %s" % (name, detail))


# ModelScope 原文
MS_400 = {"error": {"message": "routed_dp_rank=2 out of range [0, 1)",
                    "type": "invalid_request_error", "param": "", "code": "invalid_request"}}


def _routing_env(G, dead_path):
    G.CFG = {
        "cooldown_seconds": {"rate_limited": 60, "server_error": 30, "auth_error": 3600,
                             "timeout": 120, "upstream_fault": 60,
                             "upstream_fault_max": 1800},
        "max_request_sec": 60,
        "request_timeout_sec": 5,
        "auto_sync": {"dead_models_path": dead_path},
        "output_budget": {"enabled": False},
    }
    G.reset_outb()


class _FakeCD(object):
    def __init__(self):
        self.sets = []

    def available(self, mk):
        return True

    def set(self, mk, sec, why):
        self.sets.append((mk, sec, why))

    def reason(self, mk):
        return None

    def earliest(self, keys):
        return 0


def test_classifier():
    import free_llm_gateway as G

    check("A1 modelscope routed_dp_rank 判上游故障",
          G.is_upstream_routing_fault(400, MS_400) is True)
    check("A2 'out of range [0, 1)' 区间越界也判故障",
          G.is_upstream_routing_fault(400, {"error": {"message": "index out of range [0, 1)"}}) is True)
    check("A3 'no available instance' 判故障",
          G.is_upstream_routing_fault(503, {"error": "no available instance"}) is False,
          "503 不属本分类器(由 is_server_error 处理)")
    check("A4 'no available instance'(400) 判故障",
          G.is_upstream_routing_fault(400, {"error": "no available instance"}) is True)
    check("A5 真参数错不误判",
          G.is_upstream_routing_fault(400, {"error": {"message": "messages is required"}}) is False)
    check("A6 temperature 参数错不误判",
          G.is_upstream_routing_fault(400, {"error": {"message": "bad temperature value"}}) is False)
    check("A7 body 过大不误判",
          G.is_upstream_routing_fault(400, {"error": "Failed to buffer the request body: "
                                                     "length limit exceeded"}) is False)
    check("A8 401 不误判", G.is_upstream_routing_fault(401, MS_400) is False)
    check("A9 200 不误判",
          G.is_upstream_routing_fault(200, {"choices": [{"message": {"content": "ok"}}]}) is False)
    check("A10 字符串 body 也能认",
          G.is_upstream_routing_fault(400, '{"message":"routed_dp_rank=2 out of range [0, 1)"}') is True)


def test_backoff():
    import free_llm_gateway as G

    G._FAULT_STREAK.clear()
    G.CFG = {"cooldown_seconds": {"upstream_fault": 60, "upstream_fault_max": 1800}}
    s1, n1 = G._note_upstream_fault("g::m::k")
    s2, n2 = G._note_upstream_fault("g::m::k")
    s3, n3 = G._note_upstream_fault("g::m::k")
    check("B1 首次 60s", (s1, n1) == (60, 1), "got=%s/%s" % (s1, n1))
    check("B2 第二次翻倍 120s", (s2, n2) == (120, 2), "got=%s/%s" % (s2, n2))
    check("B3 第三次 240s", (s3, n3) == (240, 3), "got=%s/%s" % (s3, n3))
    for _ in range(10):
        s, n = G._note_upstream_fault("g::m::k")
    check("B4 封顶 1800s", s == 1800, "got=%s n=%s" % (s, n))
    check("B5 不同成员独立计数", G._note_upstream_fault("g::other::k")[0] == 60)
    # 统计只看 1 小时内
    st = G._fault_stats()
    check("B6 /status 可查故障成员", "g::m::k" in st and st["g::m::k"]["count"] >= 10, str(st)[:120])
    G._FAULT_STREAK.clear()


def test_route_fault_continues():
    """fallback 链: 第 1 个成员报上游故障 -> 继续试第 2 个, 冷却 60s。"""
    import free_llm_gateway as G

    d = tempfile.mkdtemp(prefix="p8fault_")
    # 组名不同 = 各自独立计数, 本用例只验证单成员行为
    g_bad = {"name": "ms", "base_url": "http://127.0.0.1:1", "members": []}
    g_ok = {"name": "ok", "base_url": "http://127.0.0.1:1", "members": []}
    calls = []

    def fake_post(url, headers, payload, timeout, mk=None):
        calls.append(payload.get("model"))
        if payload.get("model") == "nex-pro":
            return 400, MS_400, {}
        return 200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                     "usage": {"completion_tokens": 10}}, {}

    cands = [
        {"model": "nex-pro", "_group": g_bad, "_key": "", "_key_id": "main"},
        {"model": "live", "_group": g_ok, "_key": "", "_key_id": "main"},
    ]
    old = (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT, G.LOG, G.DEAD_MODELS)
    _old_rot = G.gw_core.rotation_offset
    G._FAULT_STREAK.clear()
    try:
        _routing_env(G, os.path.join(d, "dead.json"))
        G.gw_core.rotation_offset = lambda n, salt="": 0
        G.DEAD_MODELS = {}
        G.build_candidates = lambda: list(cands)
        G.post_chat = fake_post
        G.CD = _FakeCD()
        G.KEY_STATS = None
        G.ACT = None
        G.LOG = None

        st, body, mk = G._handle_chat_raw(
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]})

        check("C1 上游故障后继续试下一个成员并成功", st == 200, "status=%s" % st)
        check("C2 两个成员都被试过", calls == ["nex-pro", "live"], "calls=%s" % calls)
        cd_bad = [s for s in G.CD.sets if s[0].startswith("ms::nex-pro")]
        check("C3 冷却为 upstream_fault=60s 而非 server_error=30s",
              bool(cd_bad) and cd_bad[0][1] == 60, "cd=%s" % cd_bad)
        check("C4 原因里标注 upstream-fault",
              bool(cd_bad) and "upstream-fault" in cd_bad[0][2], "cd=%s" % cd_bad)
        check("C5 不写死亡名单(上游运维问题, 不该标死)",
              not any("nex-pro" in k for k in G.DEAD_MODELS), "dead=%s" % list(G.DEAD_MODELS))
    finally:
        (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT, G.LOG, G.DEAD_MODELS) = old
        G.gw_core.rotation_offset = _old_rot
        G._FAULT_STREAK.clear()
        G.reset_outb()
        import shutil
        shutil.rmtree(d, ignore_errors=True)


def test_group_saturation():
    """同组 4 个成员都报上游故障: 普通组阈值 3 -> 第 4 个不再发请求。"""
    import free_llm_gateway as G

    d = tempfile.mkdtemp(prefix="p8grp_")
    g = {"name": "ms", "base_url": "http://127.0.0.1:1", "members": []}
    calls = []

    def fake_post(url, headers, payload, timeout, mk=None):
        calls.append(payload.get("model"))
        return 400, MS_400, {}

    cands = [{"model": "m%d" % i, "_group": g, "_key": "", "_key_id": "main"} for i in range(4)]
    old = (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT, G.LOG, G.DEAD_MODELS)
    _old_rot = G.gw_core.rotation_offset
    G._FAULT_STREAK.clear()
    try:
        _routing_env(G, os.path.join(d, "dead.json"))
        G.gw_core.rotation_offset = lambda n, salt="": 0
        G.DEAD_MODELS = {}
        G.build_candidates = lambda: list(cands)
        G.post_chat = fake_post
        G.CD = _FakeCD()
        G.KEY_STATS = None
        G.ACT = None
        G.LOG = None

        st, body, mk = G._handle_chat_raw(
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
        check("D1 只撞了 3 个成员就止损", calls == ["m0", "m1", "m2"], "calls=%s" % calls)
        check("D2 最终仍返回非 200 (确实全不可用)", st != 200, "status=%s" % st)
        cd = [s for s in G.CD.sets if s[0].startswith("ms::m")]
        # 冷却退避按「成员」计数(不同模型各自 x1), 所以这里都应是首次的 60s
        check("D3 每个成员各自 60s 首次冷却",
              [c[1] for c in cd] == [60, 60, 60], "cd=%s" % cd)
    finally:
        (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT, G.LOG, G.DEAD_MODELS) = old
        G.gw_core.rotation_offset = _old_rot
        G._FAULT_STREAK.clear()
        G.reset_outb()
        import shutil
        shutil.rmtree(d, ignore_errors=True)


def test_exact_match_path():
    """用户显式指定模型时走的精确匹配分支, 也必须按上游故障处理。"""
    import free_llm_gateway as G

    d = tempfile.mkdtemp(prefix="p8exact_")
    g = {"name": "ms", "base_url": "http://127.0.0.1:1", "members": []}
    calls = []

    def fake_post(url, headers, payload, timeout, mk=None):
        calls.append(payload.get("model"))
        if payload.get("model") == "nex-pro":
            return 400, MS_400, {}
        return 200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                     "usage": {"completion_tokens": 10}}, {}

    cands = [{"model": "nex-pro", "_group": g, "_key": "", "_key_id": "main"}]
    old = (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT, G.LOG, G.DEAD_MODELS)
    _old_rot = G.gw_core.rotation_offset
    G._FAULT_STREAK.clear()
    try:
        _routing_env(G, os.path.join(d, "dead.json"))
        G.gw_core.rotation_offset = lambda n, salt="": 0
        G.DEAD_MODELS = {}
        G.build_candidates = lambda: list(cands)
        G.post_chat = fake_post
        G.CD = _FakeCD()
        G.KEY_STATS = None
        G.ACT = None
        G.LOG = None

        G._handle_chat_raw({"model": "nex-pro",
                            "messages": [{"role": "user", "content": "hi"}]})
        cd = [s for s in G.CD.sets if s[0].startswith("ms::nex-pro")]
        check("F1 精确匹配路径也记为 upstream-fault",
              bool(cd) and "upstream-fault" in cd[0][2], "cd=%s" % cd)
        check("F2 精确匹配路径首选冷却 60s", bool(cd) and cd[0][1] == 60, "cd=%s" % cd)
        check("F3 精确匹配路径不写死亡名单",
              not any("nex-pro" in k for k in G.DEAD_MODELS), "dead=%s" % list(G.DEAD_MODELS))
    finally:
        (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT, G.LOG, G.DEAD_MODELS) = old
        G.gw_core.rotation_offset = _old_rot
        G._FAULT_STREAK.clear()
        G.reset_outb()
        import shutil
        shutil.rmtree(d, ignore_errors=True)


def test_probe_kind():
    import free_llm_gateway as G
    kind, _detail = G._classify_probe(400, MS_400)
    check("E1 探测分类为 UPSTREAM", kind == "UPSTREAM", "got=%s" % kind)
    kind2, _ = G._classify_probe(400, {"error": {"message": "messages is required"}})
    check("E2 真参数错仍走 ERROR(不冒充上游故障)", kind2 != "UPSTREAM", "got=%s" % kind2)
    kind3, _ = G._classify_probe(400, {"error": "Failed to buffer the request body: "
                                                "length limit exceeded"})
    check("E3 body 过大不判 UPSTREAM", kind3 != "UPSTREAM", "got=%s" % kind3)


def main():
    print("== A. 分类器 ==")
    test_classifier()
    print("== B. 冷却退避 ==")
    test_backoff()
    print("== C. fallback 接线 ==")
    test_route_fault_continues()
    print("== D. 组级止损 ==")
    test_group_saturation()
    print("== F. 精确匹配路径 ==")
    test_exact_match_path()
    print("== E. 探测分类 ==")
    test_probe_kind()
    print("\nPASS %d / FAIL %d" % (len(PASS), len(FAIL)))
    if FAIL:
        for f in FAIL:
            print("  FAILED:", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
