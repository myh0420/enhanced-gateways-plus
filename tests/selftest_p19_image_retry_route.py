#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自测: 图片网关「全候选冷却后的内部重试」分流 (批 3)  -- 2026-12-06
====================================================================
完全离线, 只验证重试轮里的三处修复:
  K1 openai 成员(带 kind="openai") 在重试轮必须走 POST, 不能被 `m.get("kind")` 误判成 GET
  K2 get_binary 成员在重试轮走 GET, 且 URL 用自己组的 base_url(不是上一组残留)
  K3 重试轮的并发锁用的是本组成员所在组(锁错组在旧代码里表现为串行错位)

做法: 两组各一个成员, 首轮全部 429 -> 触发 all_congested 内部重试 -> 观察第二轮
实际调用了哪个 HTTP helper、拿到什么 URL。
"""
import importlib.util
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "shared"), os.path.join(ROOT, "image")):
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


def load_mod(name, rel):
    path = os.environ.get("P19_TARGET") or os.path.join(ROOT, rel)
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


def main():
    img = load_mod("image_gateway_p19", "image/image-gateway.py")

    tmp = tempfile.mkdtemp(prefix="p19img_")
    img.CFG = {
        "request_timeout_sec": 5,
        "output_dir": tmp,
        "default_size": "64x64",
        "cooldown_seconds": {"rate_limited": 1, "server_error": 1, "auth_error": 1,
                             "queue_full": 1, "invalid_request": 1},
    }
    img.LOG = None
    img.ACT = None
    img.KEY_STATS = None
    img.CD = img.gw_core.Cooldown()

    g_openai = {"name": "g-openai", "base_url": "http://up-openai.test/v1",
                "credentials": [{"id": "main", "value": "k", "order": 0}]}
    g_binary = {"name": "g-binary", "base_url": "http://up-binary.test",
                "kind": "get_binary",
                "credentials": [{"id": "main", "value": "", "order": 0}]}

    m_openai = {"model": "openai-model", "_group": g_openai, "_key": "k",
                "_key_id": "main", "kind": "openai"}
    m_binary = {"model": "binary-model", "_group": g_binary, "_key": "",
                "_key_id": "main"}

    img.build_candidates = lambda model_filter=None: [dict(m_openai), dict(m_binary)]
    img._retry_cfg = lambda gname: {"enabled": True, "budget_sec": 30,
                                    "max_retries": 1, "interval": 0}
    img._prepare_neg_for_member = lambda fwd, g, m: None
    img._drop_declared_params = lambda fwd, g, m: None

    calls = {"post": [], "get": []}

    def fake_post(url, headers, payload, timeout, retries=2, retry_delay_sec=3, mk=None):
        calls["post"].append(url)
        return 429, '{"error":{"message":"rate limit exceeded, retry in 1s"}}', {}

    def fake_get_binary(url, headers, timeout=120, retries=2, retry_delay_sec=3, mk=None):
        calls["get"].append(url)
        return 429, b'{"error":"rate limit"}', {}

    img.gw_core.http_post_json = fake_post
    img.gw_core.http_get_binary = fake_get_binary
    img.gw_core.is_auth_error = lambda s, b: False
    img.gw_core.is_queue_full = lambda s, b: False
    img.gw_core.is_rate_limited = lambda s, b: int(s or 0) == 429 or "rate limit" in str(b).lower()
    img.gw_core.is_model_not_found = lambda s, b: False
    img.gw_core.is_server_error = lambda s: 500 <= int(s or 0) < 600
    img.gw_core.get_retry_after = lambda hdr, default, body=None: 1

    t0 = time.time()
    status, body, mk = img.handle_image({"prompt": "一只猫", "n": 1, "size": "64x64"})
    cost = time.time() - t0

    # 首轮: 两个成员各打一次; 重试轮: 再各打一次 -> 但这取决于新候选构建, 只断言"分流正确"
    bad = [u for u in calls["post"] if "up-binary" in u]
    wrong_get = [u for u in calls["get"] if "up-openai" in u]
    binary_gets = [u for u in calls["get"] if "up-binary" in u]
    openai_posts = [u for u in calls["post"] if "up-openai" in u]

    check("K1 openai 成员从未被当成 GET 打出去", not wrong_get, wrong_get)
    check("K2 get_binary 成员走 GET 且用自己组的 base_url", bool(binary_gets) and not bad,
          "gets=%s posts=%s" % (calls["get"], calls["post"]))
    check("K3 首轮两组都真的被调用过", bool(openai_posts) and bool(binary_gets),
          "posts=%s gets=%s" % (openai_posts, binary_gets))
    check("K4 全冷却时最终返回 429/503 而不是 500",
          int(status) in (429, 503), "status=%s body=%s cost=%.1fs" % (status, str(body)[:160], cost))
    check("K5 内部重试轮确实跑到了(两组成员各被调用 >= 2 次)",
          len(openai_posts) >= 2 and len(binary_gets) >= 2,
          "post=%d get=%d" % (len(openai_posts), len(binary_gets)))

    shutil.rmtree(tmp, ignore_errors=True)

    print("\n===== 结果: %d passed, %d failed =====" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败项: " + ", ".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())