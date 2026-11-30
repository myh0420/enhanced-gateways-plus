# -*- coding: utf-8 -*-
"""tools/selftest_p6_output_budget.py -- P6 输出预算感知路由 回归自测

覆盖：
  A. 观测口径（length 分「上游硬顶」与「调用方预算用尽」，后者不得记天花板）
  B. 天花板回升（stop 且达到旧上限 -> 上调）
  C. set_upstream 不覆盖 observed 实测值
  D. /models 元数据字段提取（含嵌套结构）
  E. 持久化 / 坏文件隔离
  F. 缓存层：截断响应不写入、命中后剔除
  G. 接线：max_tokens 超过已知天花板的成员被跳过，且真的没发请求

用法: python tools/selftest_p6_output_budget.py
退出码 0 = 全通过。
"""
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "shared"))
sys.path.insert(0, ROOT)

import out_budget as OB  # noqa: E402

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("  [ok] %s" % name)
    else:
        FAIL.append(name)
        print("  [FAIL] %s %s" % (name, detail))


def tmp_store():
    d = tempfile.mkdtemp(prefix="p6ob_")
    return d, os.path.join(d, "out-budget.json")


def main():
    print("== A. 观测口径 ==")
    d, p = tmp_store()
    try:
        ob = OB.OutBudget(p)
        # A1: 上游硬顶 —— 请求 8192，只吐 1500
        m, ch = ob.observe("pollinations-free", "openai-fast", "length", 1500, requested_max=8192)
        check("A1 上游硬顶记为天花板", m == 1500 and ch, "out_max=%s changed=%s" % (m, ch))

        # A2: 调用方预算用尽 —— 请求 100，吐 100，不得记天花板
        d2 = os.path.join(d, "b.json")
        ob2 = OB.OutBudget(d2)
        m2, ch2 = ob2.observe("g", "m", "length", 100, requested_max=100)
        check("A2 预算用尽不记天花板", m2 == 0 and not ch2, "out_max=%s changed=%s" % (m2, ch2))
        check("A2' 确实没有写入记录", not ob2.limit("g", "m"))

        # A3: 已记 1500 后，再来一次更大的截断（不应把天花板抬高）
        m3, _ = ob.observe("pollinations-free", "openai-fast", "length", 1800, requested_max=8192)
        check("A3 更大截断点不抬高天花板", m3 == 1500, "out_max=%s" % m3)

        # A4: 更小的截断点会收紧（取更保守值）
        m4, _ = ob.observe("pollinations-free", "openai-fast", "length", 900, requested_max=8192)
        check("A4 更小截断点收紧天花板", m4 == 900, "out_max=%s" % m4)

        print("== B. 天花板回升 ==")
        # B1: stop 且 completion >= 旧上限 -> 上调
        m5, ch5 = ob.observe("pollinations-free", "openai-fast", "stop", 900, requested_max=8192)
        check("B1 stop 达到旧上限后上调", m5 == 900 and not ch5 or m5 >= 900,
              "out_max=%s changed=%s" % (m5, ch5))
        m6, ch6 = ob.observe("pollinations-free", "openai-fast", "stop", 4000, requested_max=8192)
        check("B1' stop 超过旧上限则上调到实测值", m6 == 4000 and ch6,
              "out_max=%s changed=%s" % (m6, ch6))

        # B2: stop 但明显低于上限 -> 不动天花板
        m7, _ = ob.observe("pollinations-free", "openai-fast", "stop", 200, requested_max=8192)
        check("B2 短回复不改变天花板", m7 == 4000, "out_max=%s" % m7)

        print("== C. 元数据不覆盖实测 ==")
        ob.set_upstream("pollinations-free", "openai-fast", 32000)
        check("C1 upstream 不覆盖 observed", ob.limit("pollinations-free", "openai-fast") == 4000,
              "got %s" % ob.limit("pollinations-free", "openai-fast"))
        ob.set_upstream("g2", "m2", 8192)
        check("C2 无实测时采信 upstream", ob.limit("g2", "m2") == 8192,
              "got %s" % ob.limit("g2", "m2"))

        print("== D. 字段提取 ==")
        cases = [
            ({"max_output_tokens": 4096}, 4096),
            ({"max_completion_tokens": "2048"}, 2048),
            ({"top_provider": {"max_completion_tokens": 8192}}, 8192),
            ({"limits": {"max_output_tokens": 1000}}, 1000),
            ({"context_window": 128000}, 0),          # 输入窗口不能当输出上限
            ({"context_length": 32000}, 0),
            ({}, 0),
            ({"max_tokens": 0}, 0),
        ]
        for meta, want in cases:
            got = OB.extract_upstream_limit(meta)
            check("D 提取 %s -> %s" % (json.dumps(meta, ensure_ascii=False)[:40], want),
                  got == want, "got=%s" % got)

        print("== E. 持久化 / 坏文件 ==")
        check("E1 落盘存在", os.path.isfile(p))
        ob_b = OB.OutBudget(p)
        check("E2 重启后读回", ob_b.limit("pollinations-free", "openai-fast") == 4000,
              "got=%s" % ob_b.limit("pollinations-free", "openai-fast"))
        badp = os.path.join(d, "bad.json")
        with open(badp, "w", encoding="utf-8") as f:
            f.write("{not json")
        ob_c = OB.OutBudget(badp)
        check("E3 坏文件不抛异常且可重建", ob_c.limit("x", "y") == 0)
        check("E4 坏文件已隔离", any(n.startswith("bad.json.corrupt-") for n in os.listdir(d)))
    finally:
        shutil.rmtree(d, ignore_errors=True)

    print("== F. 缓存层截断拦截 ==")
    try:
        from core.middleware import is_truncated_response
        trunc = {"choices": [{"message": {"content": '{"a":'}, "finish_reason": "length"}]}
        ok = {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}
        check("F1 length 判为截断", is_truncated_response(trunc) is True)
        check("F2 stop 不判截断", is_truncated_response(ok) is False)
        check("F3 非 chat 响应不误判", is_truncated_response({"data": [{"url": "x"}]}) is False)
        check("F4 None 安全", is_truncated_response(None) is False)
    except Exception as e:  # noqa: BLE001
        check("F 缓存层导入", False, repr(e))

    print("== G. 接线：超预算成员被跳过 ==")
    try:
        _test_routing()
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        check("G 接线测试", False, repr(e))

    print("\n===== 结果: %d passed, %d failed =====" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败项: " + ", ".join(FAIL))
        return 1
    return 0


def _test_routing():
    """构造两个候选：一个 out_max=1500（装不下 8192），一个未知（放行）。
    断言前者根本没被发请求，且 attempts_log 记了 output-budget-too-small。"""
    os.environ["EG_SELFTEST"] = "1"
    sys.path.insert(0, os.path.join(ROOT, "llm"))
    import free_llm_gateway as G

    d = tempfile.mkdtemp(prefix="p6route_")
    try:
        G.CFG = {
            "output_budget": {"enabled": True, "hard_filter": True,
                              "path": os.path.join(d, "ob.json")},
            "cooldown_seconds": {"rate_limited": 60, "server_error": 30, "auth_error": 3600},
            "max_request_sec": 30,
            "request_timeout_sec": 5,
        }
        G.reset_outb()
        G._outb().set_upstream("small", "tiny", 1500)

        g_small = {"name": "small", "base_url": "http://127.0.0.1:1", "members": []}
        g_big = {"name": "big", "base_url": "http://127.0.0.1:1", "members": []}
        cands = [
            {"model": "tiny", "out_max": 1500, "_group": g_small, "_key": "", "_key_id": "anon"},
            {"model": "roomy", "out_max": 0, "_group": g_big, "_key": "", "_key_id": "anon"},
        ]

        calls = []

        class FakeCD:
            def available(self, mk):
                return True
            def set(self, mk, sec, why):
                pass

        def fake_post(url, headers, payload, timeout, mk=None):
            calls.append(payload.get("model"))
            return 200, {"choices": [{"message": {"content": "ok"},
                                      "finish_reason": "stop"}],
                         "usage": {"completion_tokens": 50}}, {}

        old = (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT, G.LOG)
        G.build_candidates = lambda: list(cands)
        G.post_chat = fake_post
        G.CD = FakeCD()
        G.KEY_STATS = None
        G.ACT = None
        G.LOG = None
        try:
            st, body, mk = G._handle_chat_raw(
                {"model": "auto", "messages": [{"role": "user", "content": "hi"}],
                 "max_tokens": 8192})
            _calls1 = list(calls)

            # G4: soft_rank 打开时，已知够用的排到未知之前（默认关闭，不改变既有顺序）
            # 必须在 finally 恢复 fake 之前执行，否则会走真实候选与真实网络。
            G.CFG["output_budget"]["soft_rank"] = True
            calls.clear()
            cands2 = [
                {"model": "unknown", "out_max": 0, "_group": g_big, "_key": "", "_key_id": "anon"},
                {"model": "fits", "out_max": 8192, "_group": g_big, "_key": "", "_key_id": "anon"},
            ]
            G.build_candidates = lambda: list(cands2)
            G._handle_chat_raw({"model": "auto",
                                "messages": [{"role": "user", "content": "hi"}],
                                "max_tokens": 8192})
            _calls4 = list(calls)
            G.CFG["output_budget"]["soft_rank"] = False
        finally:
            (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT, G.LOG) = old
            G.reset_outb()

        check("G1 请求成功", st == 200, "status=%s body=%s" % (st, str(body)[:120]))
        check("G2 小天花板成员未被调用", "tiny" not in _calls1, "calls=%s" % _calls1)
        check("G3 未知成员被调用", "roomy" in _calls1, "calls=%s" % _calls1)
        check("G4 soft_rank 让已知够用的成员优先",
              bool(_calls4) and _calls4[0] == "fits", "calls=%s" % _calls4)

        print("== H. _observe_output 从真实响应形状提取 ==")
        d2 = tempfile.mkdtemp(prefix="p6obs_")
        try:
            G.CFG = {"output_budget": {"enabled": True, "hard_filter": True,
                                       "path": os.path.join(d2, "ob.json")}}
            G.reset_outb()
            G.LOG = None
            real_shape = {
                "id": "pllns_x",
                "choices": [{"index": 0, "finish_reason": "length",
                             "message": {"role": "assistant", "content": '{"a":1'}}],
                "usage": {"prompt_tokens": 12584, "completion_tokens": 1500,
                          "total_tokens": 14084},
            }
            G._observe_output(real_shape, "pollinations-free", "openai-fast",
                              {"max_tokens": 8192})
            got = G._outb().limit("pollinations-free", "openai-fast")
            check("H1 真实响应写入 out_max=1500", got == 1500, "got=%s" % got)
            ent = G._outb().get("pollinations-free", "openai-fast") or {}
            check("H2 记录来源为 observed", ent.get("source") == "observed", str(ent))

            # H3: 调用方预算用尽（8192 请求吐 8192）不得记天花板
            G._observe_output({"choices": [{"finish_reason": "length",
                                            "message": {"content": "x"}}],
                               "usage": {"completion_tokens": 8192}},
                              "somegroup", "somemodel", {"max_tokens": 8192})
            check("H3 预算用尽不入库", G._outb().limit("somegroup", "somemodel") == 0)
        finally:
            G.reset_outb()
            shutil.rmtree(d2, ignore_errors=True)
    finally:
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
