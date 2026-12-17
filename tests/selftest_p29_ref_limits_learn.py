#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P29 自测: 参考素材上限「撞错学习」-- 2026-12-17

背景
----
上游 /models 不返回任何容量字段。2026-12-17 实测 agnes 两站
(apihub.agnes-ai.cn / api.agnes-ai.cn) 的 /v1/models 只有
id / object / created / owned_by / supported_endpoint_types,
没有参考数量、没有 max_seconds、没有像素; OpenAI 的 /models 规范里也没有。
所以「同步时拿」这条路拿不到东西。

真正权威且必然出现的信号是 400 错误体:
    {"code":"invalid_request","message":"images cannot contain more than 5 items",
     "data":{"max_images":5,"param":"images"}}
照 shared/out_budget.py 学 out_max 的套路: 撞上一次就落库, 下次提前截断。

设计
----
* 优先级: 手工 reference_limits(顶层→组→成员) > 学到值 > 不限(0)。
  手工只要显式写过某类(含显式 0=不限), 该类就与学到值无关。
* 学到值落 enh_state/ref_limits_learned.json, 带 at_ts 与 TTL(默认 30 天);
  上游放宽后不会永久卡旧值, 并可 POST /admin/ref_limits/clear 清。
* 每次截断留痕带 source=manual|learned, 日志同时打出来源。

A 解析 400 错误体  B 学习与落库  C 优先级  D TTL  E 端到端截断+来源  F 清除

用法: python tests/selftest_p29_ref_limits_learn.py
"""
import importlib.util
import json
import logging
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "shared"), os.path.join(ROOT, "video")):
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
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


def mk_member(grp_lim=None, mem_lim=None, group="agnes-video", model="agnes-video-2.5-flash"):
    g = {"name": group}
    if grp_lim is not None:
        g["reference_limits"] = grp_lim
    m = {"model": model, "_group": g}
    if mem_lim is not None:
        m["reference_limits"] = mem_lim
    return m


def reset(v):
    """清掉学到库与缓存, 每个用例从干净状态开始。"""
    try:
        os.remove(v.LEARNED_PATH)
    except OSError:
        pass
    v._learned_cache["sig"] = None
    v._learned_cache["data"] = {}


def main():
    v = load_mod("vidgw29", os.path.join("video", "video-gateway.py"))
    v.LOG = logging.getLogger("selftest-p29")
    v.LOG.addHandler(logging.NullHandler())
    v.CFG = {"default_seconds": 5, "default_resolution": "720P",
             "default_aspect_ratio": "16:9"}
    _iso = os.path.join(tempfile.gettempdir(), "eg_p29_learned.json")
    v.LEARNED_PATH = _iso
    reset(v)

    # ---------------- A 解析 400 错误体
    a1 = v._parse_ref_limit_error(
        '{"code":"invalid_request","message":"images cannot contain more than 5 items",'
        '"data":{"max_images":5,"param":"images"}}')
    check("A1 国际站结构化 max_images", a1 and a1["kind"] == "images"
          and a1["limit"] == 5 and a1["param"] == "images", a1)

    a2 = v._parse_ref_limit_error(
        '{"error":{"code":"invalid_request","message":"images 数量不能超过 5",'
        '"data":{"max_images":5,"param":"images"}}}')
    check("A2 国内站中文同义", a2 and a2["kind"] == "images" and a2["limit"] == 5, a2)

    a3 = v._parse_ref_limit_error('{"error":{"data":{"max_videos":2,"param":"videos"}}}')
    check("A3 嵌在 error.data 也能读到 videos=2",
          a3 and a3["kind"] == "videos" and a3["limit"] == 2, a3)

    a4 = v._parse_ref_limit_error(
        '{"error":{"message":"reference videos cannot contain more than 3 items"}}')
    check("A4 只有 message 也能推 videos=3",
          a4 and a4["kind"] == "videos" and a4["limit"] == 3, a4)

    a5 = v._parse_ref_limit_error('{"message":"images 最多 4 张"}')
    check("A5 中文 message 回退正则", a5 and a5["kind"] == "images" and a5["limit"] == 4, a5)

    a6 = v._parse_ref_limit_error(
        '{"code":"invalid_request","message":"aspect_ratio is not allowed in keyframe mode"}')
    check("A6 无关 400 不误学", a6 is None, a6)

    check("A7 空 body 不崩", v._parse_ref_limit_error("") is None)
    check("A8 非 JSON 不崩", v._parse_ref_limit_error("Bad Gateway") is None)

    a9 = v._parse_ref_limit_error('{"data":{"max_images":"abc"}}')
    check("A9 脏值跳过", a9 is None or a9["limit"] == 0, a9)

    a10 = v._parse_ref_limit_error('{"data":{"max_images":0}}')
    check("A10 显式 0 也算学到(不允许图片)", a10 and a10["limit"] == 0, a10)

    # ---------------- B 学习与落库
    mem = mk_member()
    got = v._learn_from_error(mem, 400,
                              '{"data":{"max_images":5,"param":"images"}}',
                              {"images": ["a"] * 6})
    check("B1 400 学成功", got and got["limit"] == 5, got)
    on_disk = json.load(open(v.LEARNED_PATH, encoding="utf-8"))
    ent = (on_disk.get("entries") or {}).get("agnes-video|agnes-video-2.5-flash") or {}
    check("B2 落库 key=组|模型", ent.get("model") == "agnes-video-2.5-flash", ent)
    rec = (ent.get("limits") or {}).get("images") or {}
    check("B3 落库含 limit/source/observed",
          rec.get("limit") == 5 and rec.get("source") == "upstream_error"
          and rec.get("observed") == 6, rec)
    check("B4 落库带时间戳(TTL 用)", isinstance(rec.get("at_ts"), (int, float)), rec)

    v._learn_from_error(mem, 400, '{"data":{"max_images":5}}', {"images": ["a"] * 6})
    on_disk = json.load(open(v.LEARNED_PATH, encoding="utf-8"))
    check("B5 同值重复学不产生多余条目",
          len(((on_disk.get("entries") or {}).get("agnes-video|agnes-video-2.5-flash") or {})
              .get("limits") or {}) == 1, on_disk)

    v._learn_from_error(mem, 400, '{"data":{"max_images":4}}', {"images": ["a"] * 6})
    check("B6 上游变了就跟新(5->4)", v._learned_limits(mem)["images"]["limit"] == 4,
          v._learned_limits(mem))

    reset(v)
    check("B7 500 不学", v._learn_from_error(mem, 500,
          '{"data":{"max_images":5}}', None) is None)
    check("B8 无上限的 400 不学", v._learn_from_error(mem, 400,
          '{"message":"bad prompt"}', None) is None)
    check("B9 学不到时不留垃圾文件", not os.path.exists(v.LEARNED_PATH))

    v._learn_from_error(mem, 400, '{"data":{"max_images":5}}', None)
    check("B10 未给 sent 时 observed 为空不报错",
          v._learned_limits(mem)["images"]["observed"] is None,
          v._learned_limits(mem))

    # ---------------- C 优先级: 手工 > 学到
    reset(v)
    v._learn_from_error(mem, 400, '{"data":{"max_images":5}}', None)
    lim, src = v._merged_limits(mk_member())
    check("C1 只有学到 -> learned", lim["images"] == 5 and src["images"] == "learned", (lim, src))

    lim, src = v._merged_limits(mk_member({"images": 8}))
    check("C2 组级手工 8 压过学到 5", lim["images"] == 8 and src["images"] == "manual",
          (lim, src))

    lim, src = v._merged_limits(mk_member(None, {"images": 0}))
    check("C3 成员显式 0=不限, 学到值不参与",
          lim["images"] == 0 and src["images"] == "manual", (lim, src))

    v.CFG["reference_limits"] = {"images": 3}
    lim, src = v._merged_limits(mk_member())
    check("C4 顶层手工 3 压过学到 5", lim["images"] == 3 and src["images"] == "manual",
          (lim, src))
    del v.CFG["reference_limits"]

    v._learn_from_error(mem, 400, '{"data":{"max_videos":2}}', None)
    lim, src = v._merged_limits(mk_member({"images": 8}))
    check("C5 按类独立: 图片手工/视频学到",
          lim["images"] == 8 and lim["videos"] == 2
          and src["images"] == "manual" and src["videos"] == "learned", (lim, src))

    # 学到值只对学到的那个模型生效
    other = mk_member(model="agnes-video-2.5")
    lim, src = v._merged_limits(other)
    check("C6 别名的模型不受影响", lim["images"] == 0 and src["images"] == "none",
          (lim, src))

    # ---------------- D TTL
    reset(v)
    v._learn_from_error(mem, 400, '{"data":{"max_images":5}}', None)
    doc = json.load(open(v.LEARNED_PATH, encoding="utf-8"))
    key = "agnes-video|agnes-video-2.5-flash"
    doc["entries"][key]["limits"]["images"]["at_ts"] = time.time() - 40 * 86400
    json.dump(doc, open(v.LEARNED_PATH, "w", encoding="utf-8"))
    v._learned_cache["sig"] = None
    lim, src = v._merged_limits(mk_member())
    check("D1 超过 TTL(30天) 的学到值失效", lim["images"] == 0 and src["images"] == "none",
          (lim, src))

    v.CFG["reference_limits_learned_ttl_days"] = 0
    v._learned_cache["sig"] = None
    lim, src = v._merged_limits(mk_member())
    check("D2 TTL=0 表示不过期", lim["images"] == 5 and src["images"] == "learned",
          (lim, src))
    del v.CFG["reference_limits_learned_ttl_days"]

    # ---------------- E 端到端截断 + 来源留痕
    reset(v)
    v._learn_from_error(mem, 400, '{"data":{"max_images":5}}', None)
    six = ["img%d" % i for i in range(6)]
    out = v._cap_reference_arrays({"images": list(six)}, mk_member())
    cap = (out.get("_eg_ref_capped") or {}).get("images") or {}
    check("E1 学到值直接生效 6->5", out["images"] == six[:5], out.get("images"))
    check("E2 留痕标明来源 learned", cap.get("source") == "learned", cap)
    check("E3 内部键不外泄",
          "_eg_ref_capped" not in v._strip_internal(out), v._strip_internal(out))

    out = v._cap_reference_arrays({"images": list(six)}, mk_member({"images": 3}))
    check("E4 手工 3 覆盖学到 5, 来源 manual",
          out["images"] == six[:3]
          and (out["_eg_ref_capped"]["images"]["source"] == "manual"), out)

    # 学习后不再撞同一条 400: 下一次请求正常通过(此处以"不截断=6?" 反证)
    out = v._cap_reference_arrays({"images": list(six)}, mk_member({"images": 0}))
    check("E5 手工显式不限时仍然放行 6 张(人不被机器覆盖)",
          out["images"] == six, out.get("images"))

    # ---------------- F 清除
    reset(v)
    v._learn_from_error(mem, 400, '{"data":{"max_images":5}}', None)
    v._learn_from_error(mk_member(grp_lim={"images": 9}, group="agnes-cn-video"),
                        400, '{"data":{"max_images":9}}', None)
    check("F1 两条学到值",
          len(json.load(open(v.LEARNED_PATH, encoding="utf-8"))["entries"]) == 2)

    v._learned_clear(group="agnes-cn-video")
    check("F2 按组清只掉一条",
          len(json.load(open(v.LEARNED_PATH, encoding="utf-8"))["entries"]) == 1)

    v._learned_clear(kind="images")
    check("F3 按 kind 清空后条目消失",
          len(json.load(open(v.LEARNED_PATH, encoding="utf-8"))["entries"]) == 0)

    v._learn_from_error(mem, 400, '{"data":{"max_images":5}}', None)
    v._learned_clear()
    lim, src = v._merged_limits(mk_member())
    check("F4 全清后回到不限", lim["images"] == 0 and src["images"] == "none", (lim, src))

    # 清空不影响手工配置
    v._learn_from_error(mem, 400, '{"data":{"max_images":5}}', None)
    v._learned_clear()
    lim, src = v._merged_limits(mk_member({"images": 7}))
    check("F5 清学到值不动手工配置", lim["images"] == 7 and src["images"] == "manual",
          (lim, src))

    reset(v)

    print("\n结果: PASS=%d FAIL=%d" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败项:", ", ".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
