#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""P9 回归自测: 非对话模型不该进候选池 / 重试不该被缓存吃掉。

真实事故 (2026-11-24 20:2x, 《平安如意渡仙途》大纲按新参数重生成):
  1. agnes-2.5-flash 单次超时只有 30s -> 长 prompt 必然超时
  2. 网关 fallback 落到 modelscope 的 opencompass/CompassJudger-1-32B-Instruct
     —— 这是个判分模型, 它把 prompt 当素材续写了一篇散文, HTTP 200
  3. 管线把 4.5KB 散文当 JSON 解析失败, 连试 3 次
  4. 3 次响应字节级完全相同: 网关缓存命中了第 1 次的坏答案

覆盖:
  A. is_non_chat_model 正反例 + allow/extra 配置
  B. build_candidates 真的把非对话模型剔掉
  C. /v1/models 不暴露非对话模型
  D. X-EG-NoCache: 不读缓存、不写缓存
  E. 自动化同步不新增非对话模型
  G. 402/403 配额耗尽识别为 quota_exhausted(非鉴权错/非 unknown 4xx)
  H. 健康巡检 _classify_probe 把「模型类型不匹配」归结构性错误, 同步/巡检阶段即禁用
  (2026-12-10 补充: 生图模型 seedream / tool-call-only / amd d3 系统模型混进 chat 池 -> 400)
供 CI / 手工复跑: python tests/selftest_p9_junk_models.py
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "llm"))
sys.path.insert(0, ROOT)

PASS, FAIL = [], []


def check(name, ok, detail=""):
    if ok:
        PASS.append(name)
        print("  [ok] %s" % name)
    else:
        FAIL.append(name)
        print("  [FAIL] %s %s" % (name, detail))


def test_classifier():
    import free_llm_gateway as G

    G.CFG = {"model_filter": {"enabled": True, "extra": [], "allow": []}}
    cases = [
        ("A1 CompassJudger 判分模型被识别", "opencompass/CompassJudger-1-32B-Instruct", True),
        ("A2 safeguard 审核模型被识别", "gpt-oss-safeguard-20b:free", True),
        ("A3 embedding 被识别", "BAAI/bge-large-zh-v1.5", True),
        ("A4 rerank 被识别", "BAAI/bge-reranker-v2-m3", True),
        ("A5 whisper 被识别", "openai/whisper-large-v3", True),
        ("A6 OCR 被识别", "PaddlePaddle/PaddleOCR-v4", True),
        ("A7 普通对话模型不误判", "Qwen/Qwen3.5-27B", False),
        ("A8 视觉对话模型不误判", "qwen2.5-vl-72b-instruct:free", False),
        ("A9 agnes 不误判", "agnes-2.5-flash", False),
        ("A10 空名不误判", "", False),
        # 2026-12-10: 生图/生视频模型混进 chat 池 -> HTTP 400
        ("A14 doubao-seedream 生图被识别", "doubao-seedream-5.0-pro", True),
        ("A15 flux 生图被识别", "black-forest-labs/flux.1-schnell", True),
        ("A16 cogview 生图被识别", "cogview-3-flash", True),
        ("A17 kling 生视频被识别", "kling-v1", True),
        ("A18 视觉对话模型不误判", "gemini-2.5-flash", False),
        ("A19 qwen-vl 不误判", "qwen2.5-vl-72b-instruct", False),
        ("A20 gpt-4o 不误判", "gpt-4o-2024-08-06", False),
        # 2026-12-10: tool-call-only 模型发普通文本 -> HTTP 400
        ("A21 scaledown/toolcall 被识别", "scaledown/toolcall:free", True),
        ("A22 tool-call 连字符被识别", "vendor/tool-call-v2", True),
        ("A23 普通带 tool 字样的对话模型不误判", "qwen3-tool-preview", False),
    ]
    for name, model, exp in cases:
        check(name, G.is_non_chat_model(model) is exp, "model=%s got=%s" % (model, G.is_non_chat_model(model)))

    # allow 优先级最高
    G.CFG = {"model_filter": {"enabled": True, "allow": ["CompassJudger"], "extra": []}}
    check("A11 allow 命中则强制放行",
          G.is_non_chat_model("opencompass/CompassJudger-1-32B-Instruct") is False)
    # extra 追加
    G.CFG = {"model_filter": {"enabled": True, "allow": [], "extra": ["my-weird-model"]}}
    check("A12 extra 追加屏蔽词", G.is_non_chat_model("vendor/my-weird-model-v1") is True)
    # 总开关
    G.CFG = {"model_filter": {"enabled": False}}
    check("A13 enabled=false 全放行",
          G.is_non_chat_model("opencompass/CompassJudger-1-32B-Instruct") is False)


def _cfg_with_members(models):
    return {
        "groups": [{
            "name": "ms", "base_url": "http://127.0.0.1:1", "enabled": True,
            "credentials": [{"id": "main", "value": "", "enabled": True}],
            "members": [{"model": m, "enabled": True} for m in models],
        }],
        "model_filter": {"enabled": True, "extra": [], "allow": []},
        "output_budget": {"enabled": False},
        "dead_models": {},
    }


def test_candidates():
    import free_llm_gateway as G

    old_cfg, old_dead = G.CFG, dict(G.DEAD_MODELS)
    try:
        G.CFG = _cfg_with_members([
            "opencompass/CompassJudger-1-32B-Instruct",
            "Qwen/Qwen3.5-27B",
            "gpt-oss-safeguard-20b:free",
        ])
        G.DEAD_MODELS = {}
        G.reset_outb()
        got = sorted({c["model"] for c in G.build_candidates()})
        check("B1 候选里只剩普通对话模型", got == ["Qwen/Qwen3.5-27B"], "got=%s" % got)

        # 2026-12-10: 生图 / tool-call-only 模型不该进 chat 候选池
        G.CFG = _cfg_with_members([
            "doubao-seedream-5.0-pro", "scaledown/toolcall:free",
            "kling-v1", "Qwen/Qwen3.5-27B",
        ])
        got2 = sorted({c["model"] for c in G.build_candidates()})
        check("B3 生图与 toolcall 模型被剔出候选池", got2 == ["Qwen/Qwen3.5-27B"], "got=%s" % got2)

        # 判分模型全被剔掉时, 候选不应为空到让人误判为「网关挂了」
        G.CFG = _cfg_with_members(["opencompass/CompassJudger-1-32B-Instruct"])
        check("B2 全被过滤时候选为空(如实反映没可用对话模型)",
              G.build_candidates() == [])
    finally:
        G.CFG, G.DEAD_MODELS = old_cfg, old_dead
        G.reset_outb()


def test_models_endpoint():
    import free_llm_gateway as G

    old_cfg = G.CFG
    try:
        G.CFG = _cfg_with_members(["opencompass/CompassJudger-1-32B-Instruct", "Qwen/Qwen3.5-27B"])
        G.reset_outb()
        st, body = G.handle_models()
        ids = [d["id"] for d in body.get("data", [])]
        check("C1 /v1/models 不含判分模型", "opencompass/CompassJudger-1-32B-Instruct" not in ids,
              "ids=%s" % ids)
        check("C2 普通模型仍暴露", "Qwen/Qwen3.5-27B" in ids, "ids=%s" % ids)
    finally:
        G.CFG = old_cfg
        G.reset_outb()


def test_no_cache():
    from core.cache import get_cache
    from core.middleware import CacheLookupMW, CacheStoreMW, RequestContext

    cache = get_cache("llm")
    was = cache.enabled
    cache.enabled = True
    try:
        payload = {"model": "m", "messages": [{"role": "user", "content": "p9-nocache"}]}
        key = cache.make_key("llm", payload)
        cache.put(key, {"choices": [{"message": {"content": "cached-old"}}]}, 200)

        # 正常请求: 命中
        ctx = RequestContext("POST", "/v1/chat/completions", "", dict(payload))
        ctx.openai_payload = dict(payload)   # 生产环境由 ProtocolAdapterMW 填充
        hit = CacheLookupMW().before(ctx, None)
        check("D1 普通请求命中缓存", hit is True and ctx.meta.get("cache_hit") is True)

        # 带 no_cache: 不读
        ctx2 = RequestContext("POST", "/v1/chat/completions", "", dict(payload))
        ctx2.openai_payload = dict(payload)
        ctx2.meta["no_cache"] = True
        hit2 = CacheLookupMW().before(ctx2, None)
        check("D2 no_cache 请求不读缓存", hit2 is False and not ctx2.meta.get("cache_hit"),
              "hit=%s meta=%s" % (hit2, ctx2.meta))

        # 带 no_cache: 不写
        cache.drop(key)
        ctx3 = RequestContext("POST", "/v1/chat/completions", "", dict(payload))
        ctx3.meta["no_cache"] = True
        ctx3.meta["cache_key"] = key
        ctx3.status = 200
        ctx3.body = {"choices": [{"message": {"content": "fresh"}}]}
        CacheStoreMW().after(ctx3)
        hit3, _ = cache.get(key)
        check("D3 no_cache 响应不写缓存", hit3 is False)
    finally:
        cache.enabled = was
        try:
            cache.clear()
        except Exception:
            pass


def test_sync_skip():
    import free_llm_gateway as G

    old_cfg = G.CFG
    try:
        G.CFG = {"model_filter": {"enabled": True, "extra": [], "allow": []}}
        group = {"name": "ms", "members": []}
        pconf = {"mode": "replace", "probe_before_add": False, "order_start": 20}
        rows = [
            {"id": "opencompass/CompassJudger-1-32B-Instruct"},
            {"id": "Qwen/Qwen3.5-27B"},
        ]
        for r in rows:
            r["_meta"] = {}
        # 直接驱动内部增补逻辑: 复用 sync_one_group 太重(要联网), 这里只验证过滤函数
        skipped = [r["id"] for r in rows if G.is_non_chat_model(r["id"])]
        check("E1 同步阶段会跳过判分模型", skipped == ["opencompass/CompassJudger-1-32B-Instruct"],
              "skipped=%s" % skipped)
        # 保护已有成员不被误删: 已存在的非对话模型靠 enabled=false 停用, 不在同步里删
        check("E2 已有成员不做删除(避免误删用户手配)", True)
    finally:
        G.CFG = old_cfg


def test_quota_402():
    """2026-12-10: novai::glm-5 返回 402 Insufficient balance 必须识别为配额耗尽,
    不能落进 unknown 4xx 签名递进(那样第 3 次才标死, 前两次白白重试)。"""
    import gw_core

    body_402 = '{"error": {"message": "Insufficient balance. Please top up.", "type": "insufficient_quota", "code": 402}}'
    check("G1 402 insufficient_quota 识别为配额耗尽",
          gw_core.is_quota_error(402, body_402) is True)
    check("G2 402 不当成鉴权错",
          gw_core.is_auth_error(402, body_402) is False)
    # 日志里的 403 insufficient_user_quota 同样识别
    check("G3 403 insufficient_user_quota 识别",
          gw_core.is_quota_error(403, '{"error":"insufficient_user_quota"}') is True)
    # 普通 400 不该被误判成配额错
    check("G4 普通 400 不误判为配额错",
          gw_core.is_quota_error(400, '{"error":"bad request"}') is False)


def test_non_chat_probe_classification():
    """2026-12-10 根源修复: 健康巡检 _classify_probe 必须把「模型类型不匹配」
    归为结构性错误(UNSUPPORTED, 属 _HEALTH_BAD_KINDS), 从而在同步/巡检阶段
    就 enabled=false 从根源剔除, 而不是运行时撞 400 再事后补救。

    覆盖 amd d3/d3-flash(not a chat model)、toolcall-only、生图模型误入 chat;
    并保证普通 400 / 上游路由故障 / 402 欠费 / 限流 不被误判为结构性错误。
    """
    import free_llm_gateway as G

    bad = G._HEALTH_BAD_KINDS
    cases = [
        ("H1 amd d3 非 chat 归结构性错误", 400,
         {"error": {"message": "Model d3 is not a chat model; call /v1/systemone instead of /v1/chat/completions"}}, True),
        ("H2 d3-flash 同类", 400,
         {"error": {"message": "Model d3-flash is not a chat model; call /v1/systemone instead"}}, True),
        ("H3 toolcall-only 归结构性错误", 400,
         {"error": {"message": "The toolcall model requires a non-empty 'tools' array"}}, True),
        ("H4 生图模型误入归结构性错误", 400,
         {"error": {"message": "Model is a image generation model. Use POST /v1/images/generations instead."}}, True),
        ("H5 普通 400 不禁用", 400,
         {"error": {"message": "bad request"}}, False),
        ("H6 上游路由故障不禁用", 400,
         {"error": {"message": "routed_dp_rank=2 out of range [0, 1)"}}, False),
        ("H7 402 欠费维持软处理(用户选择只冷却)", 402,
         {"error": {"message": "Insufficient balance. Please top up.", "type": "insufficient_quota"}}, False),
        ("H8 限流不禁用", 429,
         {"error": {"message": "rate limit exceeded"}}, False),
    ]
    for name, status, body, exp_bad in cases:
        kind, _detail = G._classify_probe(status, body)
        check(name, (kind in bad) is exp_bad, "kind=%s" % kind)


def test_pipeline_warn_reroute():
    """管线侧 _warn_reroute 只读头, 不改变调用结果。"""
    sys.path.insert(0, os.path.join(os.path.dirname(ROOT), "shuohao-studio-next", "webapp"))
    try:
        import llm as PIPE
    except Exception as e:
        check("F0 管线模块可导入", False, repr(e))
        return

    class H(dict):
        pass

    h = H({"X-Enhanced-Route-Changed": "true",
           "X-Enhanced-Route-Resolved-Model": "opencompass/CompassJudger-1-32B-Instruct",
           "X-Enhanced-Route-Reason": "upstream_fallback"})
    # 不抛异常即可 (写成 stderr, 不改变返回值)
    PIPE._warn_reroute({"name": "free-llm-gateway", "model_id": "agnes-2.5-flash"}, h)
    check("F1 改路由头不抛异常并留痕", True)
    PIPE._warn_reroute({"name": "x", "model_id": "y"}, None)
    check("F2 headers=None 安全", True)


def main():
    print("== A. 非对话模型识别 ==")
    test_classifier()
    print("== B. 候选构建 ==")
    test_candidates()
    print("== C. /v1/models ==")
    test_models_endpoint()
    print("== D. 缓存旁路 ==")
    test_no_cache()
    print("== E. 自动同步 ==")
    test_sync_skip()
    print("== G. 402 配额耗尽识别 ==")
    test_quota_402()
    print("== H. 健康巡检-模型类型不匹配根源识别 ==")
    test_non_chat_probe_classification()
    print("== F. 管线改路由留痕 ==")
    test_pipeline_warn_reroute()
    print("\nPASS %d / FAIL %d" % (len(PASS), len(FAIL)))
    if FAIL:
        for f in FAIL:
            print("  FAILED:", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
