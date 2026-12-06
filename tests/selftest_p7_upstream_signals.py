#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""P7 回归自测: 上游「已经明说了」的信号要真的被用上。

覆盖四件事:
  A. Retry-After 取证:   UnoRouter 429 的 "retry in 1800s" / "every 30 min"
  B. 永久下线判定:       NVIDIA 410 Gone + "reached its end of life"
  C. 死亡名单归一:       group::model::keyID -> group::model (否则自动同步永不剔除)
  D. 接线:               410 记 model-gone / 长冷却 / 继续试下一个成员
  E. 接线:               429 文案里的 1800s 真的落到冷却上
  F. 死亡模型不再进候选、不再出现在 /v1/models
供 CI / 手工复跑: python tests/selftest_p7_upstream_signals.py
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASS, FAIL = [], []


def check(name, ok, detail=""):
    if ok:
        PASS.append(name)
        print("  [ok] %s" % name)
    else:
        FAIL.append(name)
        print("  [FAIL] %s %s" % (name, detail))


# UnoRouter 原文 (注意: 它把等待时长写在 body 里, 头里没有)
UNOROUTER_429 = (
    "Too many requests. The free tier allows 1 request(s) every 30 min per account "
    "on voyage-multilingual-2:free - nothing is used up, retry in 1800s. "
    "The paid voyage-multilingual-2 has no per-minute limit."
)


def test_retry_after():
    sys.path.insert(0, os.path.join(ROOT, "shared"))
    import gw_core

    cases = [
        ("UnoRouter retry in 1800s", {}, UNOROUTER_429, 1800),
        ("every 30 min (无 retry 文案)", {}, "1 request every 30 min per account", 1800),
        ("retry after 42s", {}, "Rate limit exceeded, retry after 42s", 42),
        ("try again in 30 seconds", {}, "try again in 30 seconds", 30),
        ("retry in 30 min", {}, "retry in 30 min", 1800),
        ("中文 30 秒后重试", {}, "请 30 秒后重试", 30),
        ("中文 每 30 分钟", {}, "每 30 分钟调用一次", 1800),
        ("无文案回落默认", {}, "Too many requests", 300),
        ("头优先于 body", {"Retry-After": "7"}, UNOROUTER_429, 7),
        ("头大小写不敏感", {"retry-after": "9"}, "", 9),
        ("超长等待被夹到 86400", {}, "retry in 999999s", 86400),
        # ovhcloud 实测回 2214574s(约 25 天): 头部路径此前完全不封顶, 会让 key 静默死一个月
        ("头里的异常长值也被夹到 86400", {"Retry-After": "2214574"}, "", 86400),
    ]
    for name, hdr, body, exp in cases:
        got = gw_core.get_retry_after(hdr, 300, body)
        check("A %s" % name, got == exp, "expected=%s got=%s" % (exp, got))


def test_model_gone():
    sys.path.insert(0, os.path.join(ROOT, "llm"))
    import free_llm_gateway as G

    nvidia_410 = {"type": "about:blank", "title": "Gone", "status": 410,
                  "detail": "The model 'deepseek-ai/deepseek-v4.1-flash' has reached "
                            "its end of life on 2026-11-16T08:00:00Z and is no longer available."}
    check("B1 410 + end of life 判永久下线", G.is_model_gone(410, nvidia_410) is True)
    check("B2 410 无 body 也判下线", G.is_model_gone(410, None) is True)
    check("B3 200 里的普通文案不误判",
          G.is_model_gone(200, {"choices": [{"message": {"content": "the end of life"}}]}) is False)
    check("B4 普通 400 参数错不误判",
          G.is_model_gone(400, {"error": {"message": "bad temperature"}}) is False)
    check("B5 'no longer available' 文案可判",
          G.is_model_gone(404, {"error": {"message": "model is no longer available"}}) is True)
    check("B6 404 仍归 invalid-model 那条路",
          G.is_invalid_model(404, {"error": {"message": "not found"}}) is True)


def test_dead_key_norm():
    sys.path.insert(0, os.path.join(ROOT, "llm"))
    import free_llm_gateway as G

    check("C1 冷却键归一为组::模型",
          G.model_dead_key("nvidia-direct::m1::main") == "nvidia-direct::m1")
    check("C2 已是两级时不变", G.model_dead_key("g::m") == "g::m")
    check("C3 单段原样返回", G.model_dead_key("weird") == "weird")


def _routing_env(G, dead_path, out_cfg=None):
    G.CFG = {
        "cooldown_seconds": {"rate_limited": 60, "server_error": 30, "auth_error": 3600},
        "max_request_sec": 30,
        "request_timeout_sec": 5,
        "auto_sync": {"dead_models_path": dead_path},
        "output_budget": out_cfg or {"enabled": False},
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


def test_route_410():
    sys.path.insert(0, os.path.join(ROOT, "llm"))
    import free_llm_gateway as G

    d = tempfile.mkdtemp(prefix="p7gone_")
    dead_path = os.path.join(d, "dead.json")
    calls = []
    nvidia_410 = {"type": "about:blank", "title": "Gone", "status": 410,
                  "detail": "The model 'compat-model' has reached its end of life "
                            "and is no longer available."}

    def fake_post(url, headers, payload, timeout, mk=None):
        calls.append(payload.get("model"))
        if payload.get("model") == "gone-model":
            return 410, nvidia_410, {}
        return 200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                     "usage": {"completion_tokens": 20}}, {}

    g_gone = {"name": "gone", "base_url": "http://127.0.0.1:1", "members": []}
    g_ok = {"name": "ok", "base_url": "http://127.0.0.1:1", "members": []}
    cands = [
        {"model": "gone-model", "_group": g_gone, "_key": "", "_key_id": "anon"},
        {"model": "live-model", "_group": g_ok, "_key": "", "_key_id": "anon"},
    ]

    old = (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT, G.LOG, G.DEAD_MODELS)
    _old_rot = G.gw_core.rotation_offset
    try:
        _routing_env(G, dead_path)
        # 关掉轮询偏移, 让候选顺序可预期 (生产默认按内容 hash 轮转, 属 P2a 既有行为)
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

        check("D1 410 后继续试下一个成员并成功", st == 200, "status=%s" % st)
        check("D2 两个成员都被试过", calls == ["gone-model", "live-model"], "calls=%s" % calls)
        check("D3 死亡名单按两级键记录", "gone::gone-model" in G.DEAD_MODELS,
              "dead=%s" % list(G.DEAD_MODELS))
        cd_gone = [s for s in G.CD.sets if s[0].startswith("gone::gone-model")]
        check("D4 410 冷却 ≥ 30 天", bool(cd_gone) and cd_gone[0][1] >= 86400 * 30,
              "cd=%s" % cd_gone)
        on_disk = {}
        if os.path.exists(dead_path):
            with open(dead_path, encoding="utf-8") as f:
                on_disk = json.load(f)
        check("D5 死亡名单已落盘", "gone::gone-model" in on_disk, "disk=%s" % list(on_disk))
    finally:
        (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT, G.LOG, G.DEAD_MODELS) = old
        G.gw_core.rotation_offset = _old_rot
        G.reset_outb()


def test_route_429():
    sys.path.insert(0, os.path.join(ROOT, "llm"))
    import free_llm_gateway as G

    d = tempfile.mkdtemp(prefix="p7rl_")

    def fake_post(url, headers, payload, timeout, mk=None):
        return 429, {"error": {"message": UNOROUTER_429}}, {}

    g = {"name": "unorouter", "base_url": "http://127.0.0.1:1", "members": []}
    cands = [{"model": "voyage-multilingual-2:free", "_group": g, "_key": "", "_key_id": "main"}]

    old = (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT, G.LOG)
    try:
        _routing_env(G, os.path.join(d, "dead.json"))
        G.build_candidates = lambda: list(cands)
        G.post_chat = fake_post
        G.CD = _FakeCD()
        G.KEY_STATS = None
        G.ACT = None
        G.LOG = None

        G._handle_chat_raw({"model": "voyage-multilingual-2:free",
                            "messages": [{"role": "user", "content": "hi"}]})
        cd = G.CD.sets[0] if G.CD.sets else None
        check("E1 429 冷却取到 body 里的 1800s", bool(cd) and cd[1] == 1800, "cd=%s" % (cd,))

        # 精确匹配路径 (user-specified) 同样要吃 body 里的时长
        G.CD.sets.clear()
        G._handle_chat_raw({"model": "voyage-multilingual-2:free",
                            "messages": [{"role": "user", "content": "hi"}]})
        cd2 = [s for s in G.CD.sets if s[0].startswith("unorouter::voyage-multilingual-2")]
        check("E2 精确匹配路径也吃 body 时长",
              any(s[1] == 1800 for s in cd2), "cd=%s" % (cd2,))
    finally:
        (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT, G.LOG) = old
        G.reset_outb()


def test_candidates_skip_dead():
    sys.path.insert(0, os.path.join(ROOT, "llm"))
    import free_llm_gateway as G

    d = tempfile.mkdtemp(prefix="p7cand_")
    grp = {"name": "gg", "base_url": "http://127.0.0.1:1",
           "members": [{"model": "deadm"}, {"model": "livem"}]}

    class FakeEG(object):
        @staticmethod
        def active_groups(groups):
            return list(groups)

        @staticmethod
        def active_members(g):
            return list(g["members"])

        @staticmethod
        def iter_active(groups):
            for g in groups:
                for m in g["members"]:
                    yield g, m

        @staticmethod
        def derive_capabilities(model):
            return []

    old = (G.CFG, G.EG, G.build_credential_list, G.DEAD_MODELS)
    try:
        _routing_env(G, os.path.join(d, "dead.json"))
        G.CFG["groups"] = [grp]
        G.EG = FakeEG
        G.build_credential_list = lambda g: [("anon", "", False)]
        G.DEAD_MODELS = {"gg::deadm": "model-gone HTTP410"}
        models = [c["model"] for c in G.build_candidates()]
        check("F1 死亡模型不进候选", models == ["livem"], "models=%s" % models)

        st, payload = G.handle_models()
        ids = [x["id"] for x in payload["data"]]
        check("F2 死亡模型不出现在 /v1/models", ids == ["livem"], "ids=%s" % ids)
    finally:
        (G.CFG, G.EG, G.build_credential_list, G.DEAD_MODELS) = old
        G.reset_outb()


def test_group_saturation():
    """上游要求等 1800s 时, 同组(单凭证)其余成员不要再撞; 多凭证组仍可试兄弟 key。"""
    sys.path.insert(0, os.path.join(ROOT, "llm"))
    import free_llm_gateway as G

    d = tempfile.mkdtemp(prefix="p7sat_")

    def run(group_name, creds, models):
        calls = []

        def fake_post(url, headers, payload, timeout, mk=None):
            calls.append(payload.get("model"))
            if payload.get("model") == models[0]:
                return 429, {"error": {"message": UNOROUTER_429}}, {}
            return 200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                         "usage": {"completion_tokens": 5}}, {}

        g = {"name": group_name, "base_url": "http://127.0.0.1:1", "members": []}
        cands = [{"model": mo, "_group": g, "_key": "", "_key_id": kid}
                 for mo, kid in zip(models, ["main", "main"])]
        old = (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT,
               G.LOG, G.build_credential_list)
        _old_rot = G.gw_core.rotation_offset
        try:
            _routing_env(G, os.path.join(d, "dead.json"))
            G.gw_core.rotation_offset = lambda n, salt="": 0
            G.build_candidates = lambda: list(cands)
            G.post_chat = fake_post
            G.CD = _FakeCD()
            G.KEY_STATS = None
            G.ACT = None
            G.LOG = None
            G.build_credential_list = lambda grp: [(c, "k", False) for c in creds]
            G._handle_chat_raw({"model": "auto",
                                "messages": [{"role": "user", "content": "hi"}]})
            return calls
        finally:
            (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT,
             G.LOG, G.build_credential_list) = old
            G.gw_core.rotation_offset = _old_rot
            G.reset_outb()

    solo = run("solo", ["main"], ["m1", "m2"])
    check("H1 单凭证组: 1800s 限流后不再撞同组其它成员", solo == ["m1"], "calls=%s" % solo)

    multi = run("multi", ["k0", "k1"], ["a", "b"])
    check("H2 多凭证组: 兄弟 key 仍会被尝试", multi == ["a", "b"], "calls=%s" % multi)


def test_timeout_cooldown():
    """读超时(HTTP 0)的冷却要长于 5xx, 否则刚挂住的成员 30 秒后又被选中再等一遍。"""
    sys.path.insert(0, os.path.join(ROOT, "llm"))
    import free_llm_gateway as G

    d = tempfile.mkdtemp(prefix="p7to_")

    def fake_post(url, headers, payload, timeout, mk=None):
        return 0, {"_error": "The read operation timed out"}, {}

    g = {"name": "slow", "base_url": "http://127.0.0.1:1", "members": []}
    cands = [{"model": "m", "_group": g, "_key": "", "_key_id": "main"}]

    old = (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT, G.LOG)
    try:
        _routing_env(G, os.path.join(d, "dead.json"))
        G.CFG["cooldown_seconds"] = {"rate_limited": 60, "server_error": 30,
                                     "timeout": 120, "auth_error": 3600}
        G.build_candidates = lambda: list(cands)
        G.post_chat = fake_post
        G.CD = _FakeCD()
        G.KEY_STATS = None
        G.ACT = None
        G.LOG = None
        G._handle_chat_raw({"model": "auto",
                            "messages": [{"role": "user", "content": "hi"}]})
        # P16 起超时改走 _note_timeout_streak 递进冷却, 标记串为
        # "timeout HTTP0 xN -> cool Ns": 首次应取配置的 timeout=120s, 而非 server_error=30s。
        cd = [s for s in G.CD.sets if "timeout HTTP0" in s[2]]
        check("I1 读超时首次冷却用 timeout=120s 而非 30s (P16 递进)",
              bool(cd) and cd[0][1] == 120, "cd=%s" % (cd,))
    finally:
        (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT, G.LOG) = old
        G.reset_outb()


def test_trace_key():
    sys.path.insert(0, os.path.join(ROOT, "shared"))
    sys.path.insert(0, os.path.join(ROOT, "llm"))
    import activity as A
    import free_llm_gateway as G

    act = A.ActivityLog(capacity=10)
    old = (G.ACT, G._http_post_json_raw)
    try:
        G.ACT = act
        G._http_post_json_raw = lambda *a, **k: (0, {"_error": "read timed out"}, {})
        aid = act.start("llm", "llm agnes-2.5-flash")
        G.post_chat("https://apihub.agnes-ai.com/v1/chat/completions", {},
                    {"model": "agnes-2.5-flash"}, 3, mk="agnes::agnes-2.5-flash::k2")
        rec = act.get(aid)
        keys = [s.get("key") for s in rec["steps"]]
        check("G1 每次尝试都带 key 槽位",
              keys == ["agnes::agnes-2.5-flash::k2"] * 2, "keys=%s" % keys)
        check("G2 进行中的记录也能看到 key",
              rec["state"] == "running" and all(keys), "state=%s" % rec["state"])
        # 没有 mk 的调用不应写入空 key 字段
        G.post_chat("https://x.example/v1/chat/completions", {}, {}, 3)
        last = act.get(aid)["steps"][-1]
        check("G3 未传 mk 时不写空 key", "key" not in last, "step=%s" % last)
    finally:
        G.ACT, G._http_post_json_raw = old


def test_group_sat_persists():
    """组饱和必须跨请求生效: 第二个请求不该再从头撞同一个组。

    以前 saturated_groups 只是单请求内的 set, 下一个请求照样从组头一个个试。
    """
    sys.path.insert(0, os.path.join(ROOT, "llm"))
    import free_llm_gateway as G

    d = tempfile.mkdtemp(prefix="p7satp_")
    calls = []

    def fake_post(url, headers, payload, timeout, mk=None):
        calls.append(payload.get("model"))
        if payload.get("model") == "m1":
            return 429, {"error": {"message": UNOROUTER_429}}, {}
        return 200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                     "usage": {"completion_tokens": 5}}, {}

    g = {"name": "satp", "base_url": "http://127.0.0.1:1", "members": []}
    cands = [{"model": mo, "_group": g, "_key": "", "_key_id": "main"}
             for mo in ("m1", "m2")]
    old = (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT,
           G.LOG, G.build_credential_list)
    _old_rot = G.gw_core.rotation_offset
    try:
        _routing_env(G, os.path.join(d, "dead.json"))
        G.gw_core.rotation_offset = lambda n, salt="": 0
        G.build_candidates = lambda: list(cands)
        G.post_chat = fake_post
        G.CD = G.Cooldown()
        G.KEY_STATS = None
        G.ACT = None
        G.LOG = None
        G.build_credential_list = lambda grp: [("main", "k", False)]

        req = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
        s1, _b1, _ = G._handle_chat_raw(dict(req))
        first_calls = list(calls)
        # 组饱和应已落进冷却表
        sat_key = G._sat_key("satp")
        cooled = not G.CD.available(sat_key)
        ttl_ok = G._sat_ttl_sec(2214574) <= 1800

        calls.clear()
        s2, b2, _ = G._handle_chat_raw(dict(req))
    finally:
        (G.CFG, G.build_candidates, G.post_chat, G.CD, G.KEY_STATS, G.ACT,
         G.LOG, G.build_credential_list) = old
        G.gw_core.rotation_offset = _old_rot
        G.reset_outb()

    check("H3 饱和写进冷却表(跨请求可见)", cooled is True, "key=%s" % sat_key)
    check("H4 组级饱和 TTL 封顶 1800s (25 天的头上游也只停半小时)",
          ttl_ok is True, "ttl=%s" % G._sat_ttl_sec(2214574))
    check("H5 第一个请求: 首次 429 后同组兄弟不再打(单凭证组)", first_calls == ["m1"] and s1 == 429,
          "calls=%s status=%s" % (first_calls, s1))
    check("H6 第二个请求: 整组已被冷却, 一次上游都不打",
          calls == [] and s2 == 429, "calls=%s status=%s" % (calls, s2))


def test_group_lock_merged():
    """流式与非流式必须共用同一把组级闸门, 否则 max_concurrency 只对一半路径生效。"""
    sys.path.insert(0, os.path.join(ROOT, "llm"))
    import free_llm_gateway as G

    old = G.CFG
    try:
        G.CFG = {"groups": [{"name": "mergecheck", "members": [],
                             "rate_limit": {"max_concurrency": 4}}]}
        a = G._group_lock("mergecheck")
        b = G._group_semaphore("mergecheck")
        c = G._group_lock("mergecheck")
    finally:
        G.CFG = old
    check("H7 _group_lock 与 _group_semaphore 是同一个对象", a is b)
    check("H8 重复取用仍返回同一实例", a is c)


def main():
    print("== A. Retry-After 取证 ==")
    test_retry_after()
    print("== B. 永久下线判定 ==")
    test_model_gone()
    print("== C. 死亡名单归一 ==")
    test_dead_key_norm()
    print("== D. 接线: 410 ==")
    test_route_410()
    print("== E. 接线: 429 文案 ==")
    test_route_429()
    print("== F. 死亡模型不再暴露 ==")
    test_candidates_skip_dead()
    print("== H. 组级饱和跳过 ==")
    test_group_saturation()
    print("== H2. 组饱和跨请求 ==")
    test_group_sat_persists()
    print("== H3. 组级闸门合并 ==")
    test_group_lock_merged()
    print("== I. 读超时冷却 ==")
    test_timeout_cooldown()
    print("== G. Key 追踪 ==")
    test_trace_key()

    print("\n===== 结果: %d passed, %d failed =====" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败项: " + ", ".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
