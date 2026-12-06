#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自测: 图片网关 _attempt_member() 重构后的行为一致性  -- 2026-12-07
====================================================================
完全离线, 只打本地 stub, 不碰任何真实上游。

覆盖重构前真实存在的四个缺陷 + 三个必须保持的行为:
  A1 首轮全 429 -> 预算内重试轮上游出图成功, 必须真的回 200 (旧: `saved` 未定义
     -> NameError 被外层 except 吞掉 -> 成功变 503, 还误冷却 30 秒)
  A2 成功响应 data[].url 必须是字符串 (旧: 重试 GET 路径拼成 tuple -> 回数组)
  B1 单次失败在 attempts 里只出现一条 (旧: GET 失败被归类两次 -> 两条)
  B2 KEY_STATS 每次失败只记一次 (旧: GET 失败重复记)
  C1 200 但坏 JSON -> invalid json / transient=False, 不当作"上游忙"
  C2 comfyui 形态未声明 endpoint 时默认落到 /sdapi/v1/text2img
  C3 参考图解析失败 -> 400 原样返回调用方 (不吞成 503)
  C4 novai-image 预扣失败 -> novai_quota, 且不发请求
"""
import base64
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "shared"), os.path.join(ROOT, "image")):
    if p not in sys.path:
        sys.path.insert(0, p)

PNG_B64 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4"
           "2mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg==")
PNG_BYTES = base64.b64decode(PNG_B64)

PASS, FAIL = [], []


def check(name, cond, detail=None):
    if cond:
        PASS.append(name)
        print("PASS", name)
    else:
        FAIL.append(name)
        print("FAIL", name, "" if detail is None else repr(detail)[:400])


def load_mod(name, rel):
    path = os.environ.get("P24_TARGET") or os.path.join(ROOT, rel)
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


def boot(tmp):
    """每个用例一份干净状态: 冷却表清空, 日志/活动/统计关掉, 冷却时长压到 1 秒"""
    img = load_mod("image_gateway_p24", "image/image-gateway.py")
    img.CFG = {
        "request_timeout_sec": 5,
        "output_dir": tmp,
        "default_size": "64x64",
        "cooldown_seconds": {"rate_limited": 1, "server_error": 1, "auth_error": 1,
                             "queue_full": 1, "invalid_request": 1},
    }
    img.LOG = None
    img.ACT = None
    img.CD = img.gw_core.Cooldown()
    img._prepare_neg_for_member = lambda fwd, g, m: None
    img._drop_declared_params = lambda fwd, g, m: None
    img.gw_core.is_auth_error = lambda s, b: False
    img.gw_core.is_queue_full = lambda s, b: False
    img.gw_core.is_rate_limited = \
        lambda s, b: int(s or 0) == 429 or "rate limit" in str(b).lower()
    img.gw_core.is_model_not_found = lambda s, b: False
    img.gw_core.is_server_error = lambda s: 500 <= int(s or 0) < 600
    img.gw_core.get_retry_after = lambda hdr, default, body=None: 1
    return img


class Stats:
    def __init__(self):
        self.rows = []

    def record(self, mk, kind):
        self.rows.append((mk, kind))


def group(name="g-a", base="http://up-a.test/v1", **kw):
    g = {"name": name, "base_url": base,
         "credentials": [{"id": "main", "value": "k", "order": 0}]}
    g.update(kw)
    return g


def member(g, model, **kw):
    m = {"model": model, "_group": g, "_key": "k", "_key_id": "main"}
    m.update(kw)
    return m


def run(img, cands, payload=None, retry=None):
    img.build_candidates = lambda model_filter=None: [dict(c) for c in cands]
    img._retry_cfg = lambda gname: retry
    return img.handle_image(payload or {"prompt": "一只猫", "n": 1, "size": "64x64"})


def case_retry_success_openai(tmp):
    """A1/A2: 首轮 429 -> 重试轮 200 (b64) 必须真的成功"""
    img = boot(tmp)
    stats = Stats()
    img.KEY_STATS = stats
    g = group()
    m = member(g, "m1", kind="openai")
    state = {"n": 0}

    def fake_post(url, headers, body, timeout, retries=2, retry_delay_sec=3, mk=None):
        state["n"] += 1
        if state["n"] == 1:
            return 429, '{"error":{"message":"rate limit exceeded"}}', {}
        return 200, json.dumps({"data": [{"b64_json": PNG_B64}]}), {}

    img.gw_core.http_post_json = fake_post
    status, body, mk = run(img, [m], retry={"enabled": True, "budget_sec": 10,
                                            "max_retries": 2, "interval": 0})
    check("A1 重试轮出图成功必须回 200", int(status) == 200,
          "status=%s body=%s" % (status, str(body)[:300]))
    url = ((body or {}).get("data") or [{}])[0].get("url")
    saved = (body or {}).get("saved") or []
    # 上游回的是 b64_json 时 data[] 原样透传 (与改造前一致), 本地地址在 saved[].local_url
    check("A2 b64 上游: data[] 透传 b64_json, saved[].local_url 是字符串",
          "b64_json" in ((body or {}).get("data") or [{}])[0]
          and isinstance((saved[0].get("local_url") if saved else None), str)
          and "/files/" in (saved[0].get("local_url") if saved else ""),
          {"data": (body or {}).get("data"), "saved": saved, "url": url})
    check("A3 saved[0].ok 且文件真的落盘",
          bool(saved) and saved[0].get("ok") and os.path.isfile(saved[0].get("local_path") or ""),
          saved)
    check("A4 返回 member_key 非空", bool(mk), mk)
    att = ((body or {}).get("_gateway") or {}).get("attempts") or []
    check("A5 首轮失败被记入 attempts 且只有一条",
          len(att) == 1 and att[0].get("kind") == "rate_limited", att)
    check("A6 KEY_STATS 里 ok 只记一次",
          sum(1 for _mk, k in stats.rows if k == "ok") == 1, stats.rows)


def case_retry_success_binary(tmp):
    """A2: GET 二进制在重试轮成功, url 必须是字符串 (旧代码是 tuple)"""
    img = boot(tmp)
    g = group("g-bin", "http://up-bin.test", kind="get_binary")
    g["endpoint"] = "/prompt/{prompt}"
    m = member(g, "bin1")
    state = {"n": 0}

    def fake_get(url, headers, timeout=120, retries=2, retry_delay_sec=3, mk=None):
        state["n"] += 1
        if state["n"] == 1:
            return 429, b'{"error":"rate limit"}', {}
        return 200, PNG_BYTES, {}

    img.gw_core.http_get_binary = fake_get
    status, body, mk = run(img, [m], retry={"enabled": True, "budget_sec": 10,
                                            "max_retries": 2, "interval": 0})
    check("B1 重试 GET 成功回 200", int(status) == 200,
          "status=%s body=%s" % (status, str(body)[:300]))
    url = ((body or {}).get("data") or [{}])[0].get("url")
    check("B2 GET 成功 data[].url 是字符串而不是数组", isinstance(url, str) and "/files/" in (url or ""), url)
    saved = (body or {}).get("saved") or []
    check("B3 GET 成功文件落盘且是 .png",
          bool(saved) and saved[0].get("ok") and str(saved[0].get("file", "")).endswith(".png"),
          saved)


def case_no_duplicate_attempt(tmp):
    """B1/B2: 一次失败只能产生一条 attempt; 关掉重试后直回 429"""
    img = boot(tmp)
    stats = Stats()
    img.KEY_STATS = stats
    g = group()
    m = member(g, "m1", kind="openai")
    img.gw_core.http_post_json = \
        lambda url, headers, body, timeout, retries=2, retry_delay_sec=3, mk=None: \
        (429, '{"error":{"message":"rate limit"}}', {})
    status, body, mk = run(img, [m], retry=None)
    att = ((body or {}).get("error") or {}).get("attempts") or []
    check("B4 单次失败 attempts 只有一条", len(att) == 1, att)
    check("B5 单次失败 KEY_STATS 只记一次",
          len([1 for _mk, k in stats.rows if k == "rate_limited"]) == 1, stats.rows)
    check("B6 无重试配置时回 429 且带 attempts", int(status) == 429 and bool(att),
          "status=%s" % status)

    # GET 形态同样不能出现两条
    img2 = boot(tmp)
    g2 = group("g-bin", "http://up-bin.test", kind="get_binary")
    g2["endpoint"] = "/prompt/{prompt}"
    img2.gw_core.http_get_binary = \
        lambda url, headers, timeout=120, retries=2, retry_delay_sec=3, mk=None: \
        (429, b'{"error":"rate limit"}', {})
    status2, body2, _ = run(img2, [member(g2, "bin1")], retry=None)
    att2 = ((body2 or {}).get("error") or {}).get("attempts") or []
    check("B7 GET 形态失败也只记一条", len(att2) == 1, att2)


def case_bad_json(tmp):
    """C1: 200 但坏 JSON -> invalid json, 不算上游忙"""
    img = boot(tmp)
    g = group()
    img.gw_core.http_post_json = \
        lambda url, headers, body, timeout, retries=2, retry_delay_sec=3, mk=None: \
        (200, "not-a-json", {})
    status, body, _ = run(img, [member(g, "m1")], retry=None)
    att = ((body or {}).get("error") or {}).get("attempts") or []
    check("C1 坏 JSON 记为 invalid json 且非 transient",
          bool(att) and att[0].get("error") == "invalid json"
          and att[0].get("transient") is False, att)
    check("C2 坏 JSON 不进入「上游忙」分支", int(status) == 429, status)


def case_comfyui_default_endpoint(tmp):
    """C3: comfyui 未声明 endpoint 时默认 /sdapi/v1/text2img"""
    img = boot(tmp)
    g = group("g-comfy", "http://up-comfy.test", kind="comfyui")
    seen = {}

    def fake_post(url, headers, body, timeout, retries=2, retry_delay_sec=3, mk=None):
        seen["url"] = url
        return 200, json.dumps({"images": [PNG_B64]}), {}

    img.gw_core.http_post_json = fake_post
    status, body, _ = run(img, [member(g, "sd1")], retry=None)
    check("C3 comfyui 默认端点落到 /sdapi/v1/text2img",
          seen.get("url") == "http://up-comfy.test/sdapi/v1/text2img", seen.get("url"))
    check("C4 comfyui 成功回 200 且 data[].url 为字符串",
          int(status) == 200
          and isinstance(((body or {}).get("data") or [{}])[0].get("url"), str),
          "status=%s body=%s" % (status, str(body)[:200]))


def case_img2img_fatal(tmp):
    """C5: 参考图解析失败 -> 400 原样返回"""
    img = boot(tmp)
    g = group("g-i2i", "http://up-i2i.test/v1", img2img={"field": "image"})

    def boom(payload, cfg):
        raise img.ImageResolveError("本地路径不存在")

    img.pack_img2img = boom
    img.gw_core.http_post_json = \
        lambda *a, **k: (200, json.dumps({"data": [{"b64_json": PNG_B64}]}), {})
    status, body, _ = run(img, [member(g, "m1")],
                          payload={"prompt": "改风格", "image": "C:/nope.png"})
    check("C5 参考图解析失败回 400 且带原因",
          int(status) == 400 and "参考图解析失败" in str(((body or {}).get("error") or {}).get("message")),
          "status=%s body=%s" % (status, str(body)[:200]))


def case_novai_quota(tmp):
    """C6: novai-image 预扣失败 -> novai_quota, 不发请求"""
    img = boot(tmp)

    class FakeNovai:
        @staticmethod
        def reserve(bucket):
            return False, "novai daily quota exhausted", 0, 0

        @staticmethod
        def release(bucket, n):
            return None

    img.NOVAI = FakeNovai
    g = group("novai-image", "http://up-novai.test/v1")
    called = {"n": 0}

    def fake_post(*a, **k):
        called["n"] += 1
        return 200, json.dumps({"data": [{"b64_json": PNG_B64}]}), {}

    img.gw_core.http_post_json = fake_post
    status, body, _ = run(img, [member(g, "nv1")], retry=None)
    att = ((body or {}).get("error") or {}).get("attempts") or []
    check("C6 novai 预扣失败记为 novai_quota", bool(att) and att[0].get("status") == "novai_quota", att)
    check("C7 novai 预扣失败不发请求", called["n"] == 0, called)


def main():
    tmp = tempfile.mkdtemp(prefix="p24img_")
    t0 = time.time()
    try:
        case_retry_success_openai(tmp)
        case_retry_success_binary(tmp)
        case_no_duplicate_attempt(tmp)
        case_bad_json(tmp)
        case_comfyui_default_endpoint(tmp)
        case_img2img_fatal(tmp)
        case_novai_quota(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n===== 结果: %d passed, %d failed (%.1fs) ====="
          % (len(PASS), len(FAIL), time.time() - t0))
    if FAIL:
        print("失败项: " + ", ".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())