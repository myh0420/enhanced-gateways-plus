#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自测: 图片网关「默认模型必须第一个被尝试」  -- 2026-12-07
=========================================================
重构前的真实行为 (2026-12-07 09:52 真机实测发现的):
  未显式指定 model 时, 代码先把 default_model 放首位、再追加 fallback 链,
  随后对整个候选列表做 round-robin 旋转 —— 默认模型被自己的轮转排到后面,
  明明可用却一次都没被试, 实际由更弱的 fallback 模型接单。

本测试把 rotation_offset 固定成非 0, 强制暴露这个问题:
  D1 默认模型可用 -> 第一个被请求的必须是默认模型
  D2 默认模型同组多凭证 -> 轮转只换 key, 模型仍是默认模型
  D3 默认模型不可用 -> 不报错, fallback 里任意一个接单即可 (200)
  D4 显式 model -> 只打该模型, 不会轮转到别的模型
  D5 大量 fallback 候选 + 非 0 偏移 -> 默认模型仍排第一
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

PASS, FAIL = [], []


def check(name, cond, detail=None):
    if cond:
        PASS.append(name)
        print("PASS", name)
    else:
        FAIL.append(name)
        print("FAIL", name, "" if detail is None else repr(detail)[:400])


def load_mod(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


def cand(gname, model, key_id="k1", base="http://up.test/v1"):
    g = {"name": gname, "base_url": base,
         "credentials": [{"id": key_id, "value": "k", "order": 0}]}
    return {"model": model, "_group": g, "_key": "k", "_key_id": key_id}


def boot(tmp, all_cands, default_model="default-model", offset=1):
    """offset 非 0: 模拟轮转确实发生, 用来暴露「默认模型被转走」"""
    img = load_mod("image_gateway_p25", "image/image-gateway.py")
    img.CFG = {
        "request_timeout_sec": 5,
        "output_dir": tmp,
        "default_size": "64x64",
        "default_model": default_model,
        "cooldown_seconds": {"rate_limited": 1, "server_error": 1, "auth_error": 1,
                             "queue_full": 1, "invalid_request": 1},
    }
    img.LOG = None
    img.ACT = None
    img.CD = img.gw_core.Cooldown()
    img._prepare_neg_for_member = lambda fwd, g, m: None
    img._drop_declared_params = lambda fwd, g, m: None
    img._retry_cfg = lambda gname: None

    def fake_build(model_filter=None):
        return [dict(c) for c in all_cands
                if not model_filter or c["model"] == model_filter]

    img.build_candidates = fake_build
    # 关键: 强制非 0 偏移, 让「整表旋转」这种错误写法立刻表现为顺序错乱
    img.gw_core.rotation_offset = lambda n, salt=None: offset if n > 1 else 0
    img.calls = []

    def fake_post(url, headers, body, timeout, retries=2, retry_delay_sec=3, mk=None):
        img.calls.append(body.get("model"))
        return 200, json.dumps({"data": [{"b64_json": PNG_B64}]}), {}

    img.gw_core.http_post_json = fake_post
    return img


def case_default_first(tmp):
    """D1: 默认模型 + 2 个 fallback, 偏移非 0 也必须是默认模型先打"""
    all_c = [cand("g-default", "default-model"),
             cand("g-f1", "fallback-1"), cand("g-f2", "fallback-2")]
    img = boot(tmp, all_c)
    status, body, mk = img.handle_image({"prompt": "一只猫", "n": 1, "size": "64x64"})
    check("D1 第一个被请求的是默认模型",
          img.calls[:1] == ["default-model"], img.calls)
    check("D2 成功回的也是默认模型",
          int(status) == 200 and (body or {}).get("_gateway", {}).get("model") == "default-model",
          "status=%s gw=%s" % (status, (body or {}).get("_gateway")))


def case_multi_key(tmp):
    """D2: 同一默认模型两个凭证, 轮转只换 key"""
    all_c = [cand("g-default", "default-model", "k1"),
             cand("g-default", "default-model", "k2"),
             cand("g-f1", "fallback-1")]
    img = boot(tmp, all_c)
    img.handle_image({"prompt": "一只猫", "n": 1, "size": "64x64"})
    check("D3 多凭证时轮转不改变模型 (仍是默认模型)", img.calls[:1] == ["default-model"], img.calls)


def case_default_missing(tmp):
    """D3: 默认模型不可用 -> head 为空, fallback 顶上且不报错"""
    all_c = [cand("g-f1", "fallback-1"), cand("g-f2", "fallback-2")]
    img = boot(tmp, all_c, default_model="default-model")
    status, body, mk = img.handle_image({"prompt": "一只猫", "n": 1, "size": "64x64"})
    check("D4 默认模型缺失时 fallback 接单且回 200",
          int(status) == 200 and img.calls and img.calls[0] in ("fallback-1", "fallback-2"),
          "status=%s calls=%s" % (status, img.calls))


def case_explicit_model(tmp):
    """D4: 显式 model 只打该模型"""
    all_c = [cand("g-default", "default-model"),
             cand("g-f1", "fallback-1"), cand("g-f2", "fallback-2")]
    img = boot(tmp, all_c)
    status, _, _ = img.handle_image({"prompt": "一只猫", "model": "fallback-2",
                                     "n": 1, "size": "64x64"})
    check("D5 显式 model 只打指定模型",
          int(status) == 200 and img.calls and set(img.calls) == {"fallback-2"}, img.calls)


def case_many_fallbacks(tmp):
    """D5: 默认模型 + 5 个 fallback, 偏移 3 也不能把它挤走"""
    all_c = [cand("g-default", "default-model")] + \
            [cand("g-f%d" % i, "fallback-%d" % i) for i in range(1, 6)]
    img = boot(tmp, all_c, offset=3)
    img.handle_image({"prompt": "一只猫", "n": 1, "size": "64x64"})
    check("D6 5 个 fallback + 偏移 3, 默认模型仍排第一",
          img.calls[:1] == ["default-model"], img.calls)


def main():
    tmp = tempfile.mkdtemp(prefix="p25img_")
    t0 = time.time()
    try:
        case_default_first(tmp)
        case_multi_key(tmp)
        case_default_missing(tmp)
        case_explicit_model(tmp)
        case_many_fallbacks(tmp)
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