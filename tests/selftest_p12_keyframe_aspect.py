#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自测: 关键帧模式剥掉 aspect_ratio (P12) -- 2026-11-27
=====================================================
完全离线: 直接调 normalize_video_params，不起服务、不碰上游。

覆盖:
  A 显式 mode=keyframe + 图 -> 剥 aspect_ratio，保留 mode/image/image_url (P13 修复丢图)
  B 由 image 推断 keyframe   -> 剥
  C 由首尾帧推断 keyframe    -> 剥
  D text 模式               -> 保留 aspect_ratio（老行为不变）
  E reference 模式          -> 保留 aspect_ratio
  F 未开启开关的组           -> 保留（其他厂商零影响）
  G size 用像素写法          -> 剥，且内部 _size_pixel 不外泄
  H request_overrides set   -> 仍被剥（兜底放在覆写之后）
  I 成员级开关               -> 剥
  J 显式 keyframe 无图        -> 剥
  K 真实配置只有 agnes-video 开启
  L 显式 mode=text/reference + 图 -> 互斥清理剥掉图
  M mode 别名 image2video + 图 -> 归一 keyframe 且图保留
  N 由 image 推断模式 -> 图保留（老行为不变）
  O 显式 keyframe + image + first_frame -> 两者都保留

用法: python tests/selftest_p12_keyframe_aspect.py
"""
import importlib.util
import json
import logging
import os
import sys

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
    path = os.path.join(ROOT, rel)
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


def mk_member(group_drop=False, member_drop=False, overrides=None):
    g = {"name": "agnes-video"}
    if group_drop:
        g["keyframe_drop_aspect_ratio"] = True
    m = {"model": "agnes-video-2.5-flash", "_group": g}
    if member_drop:
        m["keyframe_drop_aspect_ratio"] = True
    if overrides:
        m["request_overrides"] = overrides
    return m


def main():
    v = load_mod("vidgw12", os.path.join("video", "video-gateway.py"))
    v.LOG = logging.getLogger("selftest-p12")
    v.LOG.addHandler(logging.NullHandler())
    v.CFG = {"default_seconds": 5, "default_resolution": "720P",
             "default_aspect_ratio": "16:9"}

    on = mk_member(group_drop=True)

    # A 显式 keyframe + image
    out = v.normalize_video_params(
        {"prompt": "一只猫", "mode": "keyframe", "image": "abc",
         "aspect_ratio": "16:9", "size": "1280x720"}, on)
    check("A1 显式 keyframe 剥 aspect_ratio", "aspect_ratio" not in out, out)
    check("A2 mode 保留 keyframe", out.get("mode") == "keyframe", out)
    check("A3 显式 keyframe 的 image 保留", out.get("image") == "abc", out)
    out = v.normalize_video_params(
        {"prompt": "x", "mode": "keyframe", "image_url": "http://x/y.png"}, on)
    check("A4 显式 keyframe 的 image_url 保留",
          out.get("image_url") == "http://x/y.png", out)

    # B 由 image 推断
    out = v.normalize_video_params({"prompt": "x", "image": "abc"}, on)
    check("B 推断 keyframe 也剥", "aspect_ratio" not in out, out)

    # C 首尾帧推断
    out = v.normalize_video_params({"prompt": "x", "first_frame": "a", "last_frame": "b"}, on)
    check("C 首尾帧 keyframe 也剥", "aspect_ratio" not in out, out)

    # D text 模式保留
    out = v.normalize_video_params(
        {"prompt": "x", "mode": "text", "aspect_ratio": "9:16"}, on)
    check("D1 text 保留 aspect_ratio", out.get("aspect_ratio") == "9:16", out)
    out = v.normalize_video_params({"prompt": "x"}, on)
    check("D2 text 默认值仍在", out.get("aspect_ratio") == "16:9", out)

    # E reference 模式保留
    out = v.normalize_video_params(
        {"prompt": "x", "reference_images": ["u"], "aspect_ratio": "1:1"}, on)
    check("E reference 保留 aspect_ratio",
          out.get("mode") == "reference" and out.get("aspect_ratio") == "1:1", out)

    # F 未开启的组零影响
    off = mk_member(group_drop=False)
    out = v.normalize_video_params({"prompt": "x", "image": "abc", "aspect_ratio": "16:9"}, off)
    check("F 未开启组保留 aspect_ratio", out.get("aspect_ratio") == "16:9", out)

    # G 像素写法：推导出的比例也要剥，_size_pixel 不能外泄
    out = v.normalize_video_params({"prompt": "x", "image": "abc", "size": "1280x720"}, on)
    check("G1 像素写法推出比例也剥", "aspect_ratio" not in out, out)
    check("G2 size 仍是档位", out.get("size") == "720P", out)
    check("G3 内部字段不外泄", "_size_pixel" not in out, out)

    # H 覆写里 set 了比例也要剥
    ovr = mk_member(group_drop=True,
                    overrides={"set": {"aspect_ratio": "4:3"}})
    out = v.normalize_video_params({"prompt": "x", "image": "abc"}, ovr)
    check("H request_overrides 注入也被剥", "aspect_ratio" not in out, out)

    # I 成员级开关
    mem = mk_member(group_drop=False, member_drop=True)
    out = v.normalize_video_params({"prompt": "x", "image": "abc", "aspect_ratio": "16:9"}, mem)
    check("I 成员级开关生效", "aspect_ratio" not in out, out)

    # J 显式 keyframe 但没带图（调用方只写 mode）
    out = v.normalize_video_params({"prompt": "x", "mode": "keyframe", "aspect_ratio": "16:9"}, on)
    check("J 显式 keyframe 无图也剥", "aspect_ratio" not in out, out)

    # K 真实配置：两个 Agnes 端点(国际站 / 国内站)都开启
    cfg = json.load(open(os.path.join(ROOT, "video", "video-config.json"), encoding="utf-8"))
    enabled = [g["name"] for g in cfg.get("groups", [])
               if g.get("keyframe_drop_aspect_ratio")]
    check("K 真实配置开了 agnes-video 与 agnes-cn-video",
          enabled == ["agnes-video", "agnes-cn-video"], enabled)

    # L 显式 text/reference 的互斥清理仍生效，不能因为提前收图就漏图
    out = v.normalize_video_params(
        {"prompt": "x", "mode": "text", "image": "abc"}, on)
    check("L1 显式 text 剥掉 image", "image" not in out, out)
    out = v.normalize_video_params(
        {"prompt": "x", "mode": "reference", "image": "abc",
         "reference_images": ["u"]}, on)
    check("L2 显式 reference 剥掉 image", "image" not in out, out)
    # 注意 video_consistency.augment 会把字符串包成 {"image_url": "u"}，属既有行为，
    # 这里只验证多图字段没被互斥清理误剥。
    check("L3 显式 reference 保留多图", bool(out.get("reference_images")), out)

    # M mode 别名归一后图仍在
    out = v.normalize_video_params(
        {"prompt": "x", "mode": "image2video", "image": "abc"}, on)
    check("M1 别名归一 keyframe", out.get("mode") == "keyframe", out)
    check("M2 别名模式 image 保留", out.get("image") == "abc", out)

    # N 由图片推断模式：图保留（改动前后一致）
    out = v.normalize_video_params({"prompt": "x", "image": "abc"}, on)
    check("N1 推断模式 image 保留", out.get("image") == "abc", out)
    out = v.normalize_video_params({"prompt": "x", "image_url": "http://x/y.png"}, on)
    check("N2 推断模式 image_url 保留", out.get("image_url") == "http://x/y.png", out)

    # O 显式 keyframe 同时给单图和首帧，两者都不能丢
    out = v.normalize_video_params(
        {"prompt": "x", "mode": "keyframe", "image": "abc", "first_frame": "f"}, on)
    check("O1 image 保留", out.get("image") == "abc", out)
    check("O2 first_frame 保留", out.get("first_frame") == "f", out)

    print("\n== 通过 %d / %d ==" % (len(PASS), len(PASS) + len(FAIL)))
    for f in FAIL:
        print("  -", f)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
