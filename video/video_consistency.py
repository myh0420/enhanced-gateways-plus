# -*- coding: utf-8 -*-
"""
video_consistency.py -- 一致性三件套 (borrowed from ai-drama-pipeline METHOD.md)

在 video-gateway.py 的 normalize_video_params 构造好 out 之后调用, 注入:
  1. style_prefix       : 风格前缀, 拼进 prompt 前缀 (通用, 对所有厂商生效)
  2. reference_images   : 角色/场景/风格锚定图, 归一为对象数组
  3. reference_videos   : 图生视频/续接用的参考视频, 归一为对象数组

请求级字段优先, 否则回落到组的 default_* (组级默认 -> 一次配置全程一致)。
纯标准库 + gw_core(仅用于路径, 实际上本模块不依赖它, 保留以便未来扩展)。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_SHARED = os.path.abspath(os.path.join(_HERE, "..", "shared"))
if _SHARED not in sys.path:
    sys.path.insert(0, _SHARED)


def _norm_media_list(raw, url_key):
    """把 reference_images / reference_videos 的输入归一为对象数组。

    接受的输入形态:
      - ["http://...", "http://..."]                       (纯字符串 URL 列表)
      - [{"image_url": "..."}, {"url": "..."}]             (已是对象)
      - 单个字符串 / 单个对象
    统一输出 [{"image_url": u}, ...] 或 [{"video_url": u}, ...]。
    返回 None 表示没有有效输入。
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raw = [raw]
    out = []
    for it in raw:
        if isinstance(it, str) and it.strip():
            out.append({url_key: it.strip()})
        elif isinstance(it, dict):
            u = it.get(url_key) or it.get("url")
            if u and str(u).strip():
                out.append({url_key: str(u).strip()})
    return out or None


def augment(out, payload, member):
    """把一致性字段注入到已部分归一的参数 dict out (原地修改)。

    out     : normalize_video_params 已构造的参数字典
    payload : 原始请求体 (OpenAI 风格)
    member  : build_candidates 产出的候选成员 (含 _group)
    """
    if not isinstance(out, dict) or not isinstance(payload, dict):
        return out
    group = (member or {}).get("_group") or {}

    # 1) style_prefix: 请求级优先, 否则组级默认; 直接拼进 prompt 前缀(通用生效)
    sp = payload.get("style_prefix")
    if not sp:
        sp = (group.get("default_style_prefix") or "").strip()
    if sp:
        sp = sp.rstrip()
        p = (out.get("prompt") or "").strip()
        out["prompt"] = (sp + " " + p).strip() if p else sp

    # 2) reference_images: 请求级优先, 否则组级默认; 归一为对象数组
    ri = payload.get("reference_images")
    if ri is None:
        ri = group.get("default_reference_images")
    ri = _norm_media_list(ri, "image_url")
    if ri:
        out["reference_images"] = ri

    # 3) reference_videos: 仅请求级(续接场景); 归一为对象数组
    rv = payload.get("reference_videos")
    rv = _norm_media_list(rv, "video_url")
    if rv:
        out["reference_videos"] = rv

    return out
