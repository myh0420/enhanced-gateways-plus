#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P28 自测: 参考素材数量上限 (按模型配置, 图片/视频/音频分开) -- 2026-12-17

背景
----
agnes /v1/videos 的 images 最多 5 张, 超了整请求 400:
    {"code":"invalid_request","message":"images cannot contain more than 5 items",
     "data":{"max_images":5,"param":"images"}}
后果很贵: 5 把 key 各打一次 400, 一段任务白等 1~3 分钟, 面板显示"失败"。
调用方(⑨)已自行截断, 但网关是无人值守的最后一道, 必须自己兜。

设计
----
* 上限按「模型」配: 顶层 -> 组 -> 成员, 后者覆盖前者; 0 或缺失 = 不限。
* 数组字段与预算类别分开: images/reference_images -> images,
  reference_videos -> videos, audios/reference_audios -> audios。
* 截断保留**前 N 项**（顺序即调用方优先级）; 不静默: WARNING 日志 +
  任务 params._eg_ref_capped 留痕, 且该内部键绝不发往上游。

A 截断与不变  B 三层覆盖与显式 0  C 视频/音频各自独立
D 端到端 normalize  E 内部键不外泄  F 真实配置核对  G 既有互斥不回归

用法: python tests/selftest_p28_video_ref_limits.py
"""
import importlib.util
import json
import logging
import os
import sys
import tempfile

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


def mk_member(grp_lim=None, mem_lim=None, drop_aspect=True):
    g = {"name": "agnes-video"}
    if drop_aspect:
        g["keyframe_drop_aspect_ratio"] = True
    if grp_lim is not None:
        g["reference_limits"] = grp_lim
    m = {"model": "agnes-video-2.5-flash", "_group": g}
    if mem_lim is not None:
        m["reference_limits"] = mem_lim
    return m


def main():
    v = load_mod("vidgw28", os.path.join("video", "video-gateway.py"))
    v.LOG = logging.getLogger("selftest-p28")
    v.LOG.addHandler(logging.NullHandler())
    v.CFG = {"default_seconds": 5, "default_resolution": "720P",
             "default_aspect_ratio": "16:9"}
    # 隔离学到值(p29 那批): 本文件只验手工配置语义, 不能受真机 enh_state 里
    # ref_limits_learned.json 影响, 否则 B5「未配上限时完全不截断」会假失败。
    _iso = os.path.join(tempfile.gettempdir(), "eg_p28_learned_isolated.json")
    try:
        os.remove(_iso)
    except OSError:
        pass
    v.LEARNED_PATH = _iso
    v._learned_cache["sig"] = None
    v._learned_cache["data"] = {}

    six = ["img%d" % i for i in range(6)]

    # ---------------- A 截断 / 不变
    out = v._cap_reference_arrays({"images": list(six)}, mk_member({"images": 5}))
    check("A1 6 张截到 5 张", out.get("images") == six[:5], out.get("images"))
    check("A2 记录保留/丢弃数",
          (out.get("_eg_ref_capped") or {}).get("images", {}).get("dropped") == 1,
          out.get("_eg_ref_capped"))

    out = v._cap_reference_arrays({"images": ["a", "b"]}, mk_member({"images": 5}))
    check("A3 未超限原样返回", out.get("images") == ["a", "b"], out)
    check("A4 未超限不留痕", "_eg_ref_capped" not in out, out)

    # ---------------- B 三层覆盖 / 显式 0
    out = v._cap_reference_arrays({"images": list(six)}, mk_member({"images": 5}, {"images": 2}))
    check("B1 成员级覆盖组级(2<5)", len(out["images"]) == 2, out.get("images"))

    out = v._cap_reference_arrays({"images": list(six)}, mk_member({"images": 5}, {"images": 0}))
    check("B2 成员级显式 0 = 不限", len(out["images"]) == 6, out.get("images"))

    v.CFG["reference_limits"] = {"images": 3}
    out = v._cap_reference_arrays({"images": list(six)}, mk_member(None, None))
    check("B3 顶层默认生效(3)", len(out["images"]) == 3, out.get("images"))
    out = v._cap_reference_arrays({"images": list(six)}, mk_member({"images": 5}, None))
    check("B4 组级覆盖顶层(5)", len(out["images"]) == 5, out.get("images"))
    del v.CFG["reference_limits"]

    # 无任何配置 -> 零副作用
    v.CFG.pop("reference_limits", None)
    out = v._cap_reference_arrays({"images": list(six)}, mk_member(None, None))
    check("B5 未配上限时完全不截断", out.get("images") == six and "_eg_ref_capped" not in out, out)

    # 脏值不崩
    out = v._cap_reference_arrays({"images": list(six)},
                                  mk_member({"images": "abc"}))
    check("B6 脏上限值按不限处理", len(out["images"]) == 6, out.get("images"))

    # ---------------- C 视频 / 音频各自独立
    m = mk_member({"images": 5, "videos": 2, "audios": 1})
    out = v._cap_reference_arrays({"images": list(six),
                                   "reference_videos": ["v1", "v2", "v3"],
                                   "audios": ["a1", "a2"]}, m)
    check("C1 图片按 images 上限", len(out["images"]) == 5)
    check("C2 视频按 videos 上限(2)", out["reference_videos"] == ["v1", "v2"], out["reference_videos"])
    check("C3 音频按 audios 上限(1)", out["audios"] == ["a1"], out["audios"])
    check("C4 三类分别留痕",
          set((out.get("_eg_ref_capped") or {}).keys()) ==
          {"images", "reference_videos", "audios"}, out.get("_eg_ref_capped"))

    # reference_images 与 images 共用「图片」预算
    out = v._cap_reference_arrays({"reference_images": list(six)}, mk_member({"images": 5}))
    check("C5 reference_images 走图片预算", len(out["reference_images"]) == 5)

    # ---------------- D 端到端 normalize
    out = v.normalize_video_params({"prompt": "镜头", "images": list(six)}, mk_member({"images": 5}))
    check("D1 推断 reference 模式", out.get("mode") == "reference", out.get("mode"))
    check("D2 6 张进 -> 5 张出", out.get("images") == six[:5], out.get("images"))
    check("D3 任务留痕字段在(未剥离前)", "_eg_ref_capped" in out)

    # 4 张不触发
    out = v.normalize_video_params({"prompt": "x", "images": ["a", "b", "c", "d"]},
                                   mk_member({"images": 5}))
    check("D4 4 张原样", out.get("images") == ["a", "b", "c", "d"])

    # ---------------- E 内部键不外泄
    fwd = {"model": "m", "prompt": "p", "_size_pixel": "1280x720",
           "_eg_ref_capped": {"images": {"kept": 5, "dropped": 1, "limit": 5}},
           "images": ["a"]}
    clean = v._strip_internal(fwd)
    check("E1 下划线键全部剥掉",
          set(clean.keys()) == {"model", "prompt", "images"}, clean)
    check("E2 正常字段一个不少", clean["images"] == ["a"] and clean["prompt"] == "p")

    # ---------------- F 真实配置核对
    cfg = json.load(open(os.path.join(ROOT, "video", "video-config.json"), encoding="utf-8"))
    limits = {g["name"]: (g.get("reference_limits") or {}) for g in cfg.get("groups", [])}
    for gn in ("agnes-video", "agnes-cn-video"):
        check("F1 %s images=5" % gn, int(limits.get(gn, {}).get("images") or 0) == 5, limits.get(gn))
    for gn in ("zhipu-video", "novai-video", "local-comfyui-wan"):
        check("F2 %s 未设上限(零影响)" % gn,
              not int(limits.get(gn, {}).get("images") or 0), limits.get(gn))

    # ---------------- G 既有互斥不回归
    out = v.normalize_video_params({"prompt": "x", "mode": "keyframe",
                                    "image": "kf", "images": list(six)},
                                   mk_member({"images": 5}))
    check("G1 keyframe 保留单图", out.get("image") == "kf", out.get("image"))
    check("G2 keyframe 剥掉多图数组", "images" not in out, out.get("images"))

    out = v.normalize_video_params({"prompt": "x", "mode": "text", "images": list(six)},
                                   mk_member({"images": 5}))
    check("G3 text 模式全剥且不触发上限留痕",
          "images" not in out and "_eg_ref_capped" not in out, out)

    print("\n结果: PASS=%d FAIL=%d" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败项: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
